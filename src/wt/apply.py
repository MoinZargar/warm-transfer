"""Apply engine: desired routing -> ordered UpdateSubscriptions calls.

Assumes nothing about current state, so it is idempotent and safe after any reset.
Three ordered stages across all listeners:
  1. privacy first: unsubscribe everything not desired, except hold-music
  2. subscribe everything desired
  3. unsubscribe hold-music where it is not desired
So hold = drop aria-voice, then add music; connect = add priya-voice, then drop music.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from livekit import api

from .phases import HOLD_MUSIC, TRACK_OWNER
from .trace import Trace
from .tracks import Identities, RoomSnapshot, snapshot


# UpdateSubscriptions for an identity that is not in the room (never joined, or just left) blocks
# ~3.0 s on the server and then returns 503 "no response from servers" (measured locally). Normal calls
# take p95 ~19 ms, so cap each call; a timed-out call goes through the "still present?" check.
UPDATE_TIMEOUT_S = 0.5


class ApplyAborted(Exception):
    """The call's version moved on mid-apply; the caller re-runs reconcile with the latest phase."""


class ApplyFailed(Exception):
    """A LiveKit call failed for a participant that is still present."""


def plan(routing: dict[str, frozenset[str]], snap: RoomSnapshot, ids: Identities) -> list[dict[str, tuple[list[str], bool]]]:
    """Return 3 stages; each maps listener identity -> (track sids, subscribe)."""
    stages: list[dict[str, tuple[list[str], bool]]] = [{}, {}, {}]
    for role, desired in routing.items():
        if role not in snap.present:
            continue
        listener = ids.of(role)
        others = {name: sid for name, sid in snap.sids.items() if TRACK_OWNER[name] != role}
        want = {name for name in desired if name in others}
        remove = [sid for name, sid in others.items() if name not in want and name != HOLD_MUSIC]
        remove += [sid for ident, s in snap.other_sids.items() if ident != listener for sid in s]
        add = [others[name] for name in sorted(want)]
        if remove:
            stages[0][listener] = (remove, False)
        if add:
            stages[1][listener] = (add, True)
        if HOLD_MUSIC in others and HOLD_MUSIC not in want:
            stages[2][listener] = ([others[HOLD_MUSIC]], False)
    return stages


async def apply(
    lk: api.LiveKitAPI,
    room: str,
    routing: dict[str, frozenset[str]],
    ids: Identities,
    *,
    still_current: Callable[[], Awaitable[bool]],
    trace: Trace,
    call_id: str,
    version: int,
    fail_hook: Callable[[int, str], None] | None = None,
) -> RoomSnapshot:
    snap = await snapshot(lk, room, ids)
    trace.emit("snapshot", call_id=call_id, version=version, present=sorted(snap.present), sids=snap.sids)
    stages = plan(routing, snap, ids)
    for n, stage in enumerate(stages, start=1):
        if not await still_current():
            trace.emit("apply_abort", call_id=call_id, version=version, stage=n)
            raise ApplyAborted(f"version moved before stage {n}")
        if fail_hook:
            for listener in stage:
                fail_hook(n, listener)  # test hook (case 6): may raise
        # Order matters only BETWEEN stages; calls within a stage run in parallel.
        results = await asyncio.gather(*(
            update(lk, room, listener, sids, sub, trace=trace, call_id=call_id, version=version, stage=n)
            for listener, (sids, sub) in stage.items()
        ))
        failed = [listener for listener, ok in zip(stage, results) if not ok]
        if failed:
            still_there = await snapshot(lk, room, ids)
            gone_ok = [listener for listener in failed if ids.role(listener) not in still_there.present]
            if len(gone_ok) != len(failed):
                raise ApplyFailed(f"failed for present listener(s): {sorted(set(failed) - set(gone_ok))}")
    return snap


async def update(lk: api.LiveKitAPI, room: str, listener: str, track_sids: list[str], subscribe: bool, *,
                 trace: Trace, call_id: str, version: int | None, stage: int | str) -> bool:
    """One UpdateSubscriptions call, traced. Returns False on a server error (e.g. 503 = participant gone)."""
    t = trace.now_ms()
    ok, err = True, None
    try:
        await asyncio.wait_for(lk.room.update_subscriptions(
            api.UpdateSubscriptionsRequest(room=room, identity=listener, track_sids=track_sids, subscribe=subscribe)
        ), UPDATE_TIMEOUT_S)
    except api.ServerError as e:
        ok, err = False, f"{e.code}: {e.message}"
    except asyncio.TimeoutError:
        ok, err = False, f"timeout after {UPDATE_TIMEOUT_S}s"
    trace.emit("apply", call_id=call_id, version=version, stage=stage, listener=listener, sub=subscribe,
               track_sids=track_sids, ok=ok, err=err, dur_ms=round(trace.now_ms() - t, 2))
    return ok
