"""Per-call controller: events -> conditional phase change in Postgres -> reconcile.

Postgres holds the intended phase (and so the intended routing). reconcile() reads the
LATEST phase inside a per-call asyncio.Lock and re-applies the routing for it. It runs on
every phase change and after every event that can rebuild session state, because LiveKit
does not keep server-set subscriptions across a full reconnect or republish (see "Findings: reset leak and LiveKit API" in the plan).

RECONCILE_LOCK=0 disables the lock, for the race experiment only.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from livekit import api

from .apply import ApplyAborted, apply, update
from .config import Settings, settings as default_settings
from .db import Db
from .dialer import HumanDialer
from .phases import RECONCILE_ONLY, TIMER_EVENTS, TRACK_OWNER, Action, Event, Phase, next_step, routing_for
from .timers import Timers
from .trace import Trace
from .tracks import Identities, snapshot

FailHook = Callable[[Phase, int, str], None]  # (phase being applied, stage, listener) -> may raise
View = Callable[[], tuple[set[str], dict[str, str]]]  # -> (roles present, track name -> sid), from Aria's local room view


class CallController:
    def __init__(self, *, db: Db, lk: api.LiveKitAPI, call_id: str, room: str, ids: Identities,
                 trace: Trace, dialer: HumanDialer, cfg: Settings = default_settings,
                 lock_enabled: bool | None = None, fail_hook: FailHook | None = None):
        self.db, self.lk, self.call_id, self.room, self.ids = db, lk, call_id, room, ids
        self.trace, self.dialer, self.cfg = trace, dialer, cfg
        self.lock_enabled = cfg.reconcile_lock if lock_enabled is None else lock_enabled
        self._lock = asyncio.Lock()
        self.fail_hook = fail_hook
        self.timers = Timers(self._on_timer)
        self.parked = False
        self._bg: set[asyncio.Task] = set()
        self._periodic: asyncio.Task | None = None
        self._pending: asyncio.Task | None = None   # a reconcile waiting for the lock (requests merge into it)
        self.phase_cache: Phase | None = None       # last phase this controller wrote or read
        self.view: View | None = None
        self.closed = False
        self._behind_retries = 0

    # ------------------------------------------------------------------ plumbing

    def _guard(self):
        return self._lock if self.lock_enabled else contextlib.nullcontext()

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    def start_periodic(self):
        async def loop():
            while True:
                await asyncio.sleep(self.cfg.periodic_reconcile_s)
                await self.handle(Event.PERIODIC)
        self._periodic = asyncio.create_task(loop())

    async def stop(self):
        self.closed = True
        if self._periodic:
            self._periodic.cancel()
        self.timers.cancel_all()
        for t in list(self._bg):
            t.cancel()

    async def _on_timer(self, kind: str, set_at_version: int):
        await self.handle(Event(kind), set_at_version=set_at_version)

    # ------------------------------------------------------------------ events

    async def handle(self, event: Event, *, set_at_version: int | None = None, t_trigger: float | None = None,
                     _retries: int = 0) -> None:
        event = Event(event)
        if self.closed:
            return
        if event in RECONCILE_ONLY:
            await self.request_reconcile(event, self.trace.now_ms() if t_trigger is None else t_trigger)
            return
        t_trigger = self.trace.now_ms() if t_trigger is None else t_trigger
        follow_up: Event | None = None
        retry = False
        async with self._guard():
            call = await self.db.get_call(self.call_id)
            if call is None or call.phase == Phase.DONE:
                self.trace.emit("ignored", call_id=self.call_id, event=event.value, reason="no live call")
                return
            if event in TIMER_EVENTS and set_at_version != call.version:
                self.trace.emit("ignored", call_id=self.call_id, event=event.value, reason="stale timer",
                                set_at_version=set_at_version, version=call.version)
                return
            step = next_step(call.phase, event)
            if step is None:
                self.trace.emit("ignored", call_id=self.call_id, event=event.value, reason="not in table",
                                phase=call.phase.value)
                return
            human = self.ids.of("priya") if step.to == Phase.BRIEFING else None
            new_v = await self.db.transition(self.call_id, call.version, call.phase, step.to, event.value, human)
            if new_v is None:
                self.trace.emit("stale_write", call_id=self.call_id, event=event.value, read_version=call.version)
                retry = _retries < 3
            else:
                self.phase_cache = step.to
                self.trace.emit("transition", call_id=self.call_id, **{"from": call.phase.value},
                                to=step.to.value, version=new_v, event=event.value)
                await self._pre_actions(step.actions, new_v)
                await self._reconcile_locked(event, t_trigger)
                await self._post_actions(step.actions)
                if Action.CONTINUE_DIALING in step.actions:
                    follow_up = Event.DIAL_STARTED
        if retry:
            await self.handle(event, set_at_version=set_at_version, t_trigger=t_trigger, _retries=_retries + 1)
        if follow_up:
            await self.handle(follow_up)

    async def _pre_actions(self, actions: tuple[Action, ...], version: int):
        for a in actions:
            if a == Action.DIAL:
                await self.dialer.dial(self.call_id, self.room)
            elif a == Action.START_RING_TIMER:
                self.timers.set(Event.RING_TIMEOUT.value, self.cfg.ring_timeout_s, version)
            elif a == Action.CANCEL_RING_TIMER:
                self.timers.cancel(Event.RING_TIMEOUT.value)
            elif a == Action.START_BRIEFING_DEADLINE:
                self.timers.set(Event.BRIEFING_DEADLINE.value, self.cfg.briefing_deadline_s, version)
            elif a == Action.CANCEL_BRIEFING_DEADLINE:
                self.timers.cancel(Event.BRIEFING_DEADLINE.value)
            elif a == Action.PARK_AGENT:
                self.parked = True  # demo mode: suppress idle prompts / inactivity timeout
            elif a == Action.UNPARK_AGENT:
                self.parked = False

    async def _post_actions(self, actions: tuple[Action, ...]):
        # After the new routing is applied: privacy first, then remove people.
        if Action.REMOVE_HUMAN in actions or Action.END_CALL in actions:
            await self.dialer.hangup(self.call_id, self.room)
        if Action.END_CALL in actions:
            self.timers.cancel_all()
            if self._periodic:
                self._periodic.cancel()
            try:
                await self.lk.room.delete_room(api.DeleteRoomRequest(room=self.room))
                deleted = True
            except api.ServerError:
                deleted = False
            self.trace.emit("call_ended", call_id=self.call_id, room_deleted=deleted)

    # ------------------------------------------------------------------ reconcile

    async def reconcile(self, trigger: Event = Event.PERIODIC):
        t = self.trace.now_ms()
        async with self._guard():
            await self._reconcile_locked(trigger, t)

    BEHIND_RETRY_S = 0.1
    BEHIND_MAX_RETRIES = 30   # ~3 s

    def _retry_if_server_behind(self, snap):
        """Aria's SDK can report a (re)published track before the server lists it. An unsubscribe
        for a sid the server doesn't know yet is accepted silently and does nothing, and no later
        event fires when the server catches up. So while the server's list lags Aria's own view,
        reconcile again shortly."""
        if self.view is None:
            return
        _, local = self.view()
        behind = sorted(n for n in ("aria-voice", "hold-music")
                        if n in local and snap.sids.get(n) != local[n])
        if behind and self._behind_retries < self.BEHIND_MAX_RETRIES:
            self._behind_retries += 1
            self.trace.emit("server_behind", call_id=self.call_id, tracks=behind, retry=self._behind_retries)

            async def later():
                await asyncio.sleep(self.BEHIND_RETRY_S)
                await self.request_reconcile(Event.TRACK_PUBLISHED, self.trace.now_ms())
            self.spawn(later())
        elif not behind:
            self._behind_retries = 0

    async def request_reconcile(self, trigger: Event, t_trigger: float):
        """Merge requests: if a reconcile is already waiting for the lock, it will read the latest
        state anyway, so join it instead of queueing another full apply."""
        if self._pending is not None and not self._pending.done():
            self.trace.emit("reconcile_merged", call_id=self.call_id, trigger=trigger.value)
            await asyncio.shield(self._pending)
            return

        async def run():
            async with self._guard():
                self._pending = None  # requests from now on need a new run
                await self._reconcile_locked(trigger, t_trigger)

        self._pending = self.spawn(run())
        await asyncio.shield(self._pending)

    async def privacy_fast_path(self, *, track: tuple[str, str] | None = None, listener: str | None = None,
                                trigger: Event = Event.TRACK_PUBLISHED):
        """New track or new participant: LiveKit gives it DEFAULT subscriptions. Immediately unsubscribe
        whatever the current phase forbids, using Aria's local view (no ListParticipants round trip),
        then queue a full reconcile. Runs outside the lock; the full reconcile that follows reads the
        latest phase and corrects anything this did against a phase that just changed.

        Known limit: this is a race. LiveKit may complete the default subscription to a brand-new
        track before this unsubscribe lands (human-join tail, measured in analysis.py). A publisher-side
        allow-list on the human's client would close it; documented in the plan, not built."""
        if self.closed or self.view is None:
            return
        t = self.trace.now_ms()
        if not self.cfg.fast_path:
            await self.request_reconcile(trigger, t)
            return
        phase = self.phase_cache
        if phase is None:
            call = await self.db.get_call(self.call_id)
            phase = call.phase if call else None
        if phase is None or phase == Phase.DONE:
            return
        routing = routing_for(phase)
        present, sids = self.view()
        calls: dict[str, list[str]] = {}
        if track is not None:
            name, sid = track
            owner = TRACK_OWNER.get(name)
            for role in present:
                if role != owner and name not in routing.get(role, ()):
                    calls.setdefault(self.ids.of(role), []).append(sid)
        if listener is not None and listener in present:
            forbid = [sid for name, sid in sids.items()
                      if TRACK_OWNER.get(name) != listener and name not in routing.get(listener, ())]
            if forbid:
                calls.setdefault(self.ids.of(listener), []).extend(forbid)
        if calls:
            await asyncio.gather(*(update(self.lk, self.room, who, sorted(set(s)), False, trace=self.trace,
                                          call_id=self.call_id, version=None, stage="fast")
                                   for who, s in calls.items()))
        self.trace.emit("fast_path", call_id=self.call_id, phase=phase.value, track=track, listener=listener,
                        unsubs={k: len(v) for k, v in calls.items()}, latency_ms=round(self.trace.now_ms() - t, 2))
        await self.request_reconcile(trigger, t)

    async def _reconcile_locked(self, trigger: Event, t_trigger: float):
        for attempt in range(5):
            call = await self.db.get_call(self.call_id)
            if call is None or call.phase == Phase.DONE:
                return
            self.phase_cache = call.phase

            async def still_current(v=call.version) -> bool:
                return await self.db.get_version(self.call_id) == v

            hook = (lambda n, listener, p=call.phase: self.fail_hook(p, n, listener)) if self.fail_hook else None
            try:
                snap = await apply(self.lk, self.room, routing_for(call.phase), self.ids, still_current=still_current,
                            trace=self.trace, call_id=self.call_id, version=call.version, fail_hook=hook)
            except ApplyAborted:
                continue
            except Exception as e:
                self.trace.emit("reconcile_error", call_id=self.call_id, trigger=trigger.value,
                                phase=call.phase.value, version=call.version, err=f"{type(e).__name__}: {e}")
                if call.phase == Phase.CONNECTED:
                    self.spawn(self.handle(Event.CONNECT_FAILED))
                return
            self.trace.emit("reconcile", call_id=self.call_id, trigger=trigger.value, phase=call.phase.value,
                            version=call.version, attempt=attempt,
                            latency_ms=round(self.trace.now_ms() - t_trigger, 2))
            self._retry_if_server_behind(snap)
            return
        self.trace.emit("reconcile_gave_up", call_id=self.call_id, trigger=trigger.value)

    # ------------------------------------------------------------------ participants

    def human_disconnected(self):
        """Confirm with the server before cancelling. When Aria's OWN session is rebuilt (full
        reconnect), her SDK reports every remote participant as disconnected and then connected
        again; believing that would cancel a good transfer and hang up on the human. A real
        hang-up is already gone on the server, so this check adds no waiting."""
        async def check():
            snap = await snapshot(self.lk, self.room, self.ids)
            if "priya" in snap.present:
                self.trace.emit("human_still_present", call_id=self.call_id)
            else:
                await self.handle(Event.HUMAN_LEFT)
        self.spawn(check())

    def caller_disconnected(self):
        """A caller drop may be a network blip followed by a rejoin; wait before ending the call."""
        async def check():
            await asyncio.sleep(self.cfg.caller_grace_s)
            snap = await snapshot(self.lk, self.room, self.ids)
            if "ravi" not in snap.present:
                await self.handle(Event.CALLER_LEFT)
            else:
                self.trace.emit("caller_back", call_id=self.call_id)
        self.spawn(check())
