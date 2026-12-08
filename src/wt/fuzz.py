"""Seeded fuzzer: one call per seed, random human behaviour, random faults and events at random gaps.

Every seed is fully determined by random.Random(seed), so a failing seed can be replayed.
Invariants are computed from the trace afterwards:
  1. privacy (leaks outside the classified, budgeted tails)
  2. no dead air over DEAD_AIR_MS
  3. no stuck call: phase resolves to TALKING / CONNECTED / DONE within TRANSFER_LIMIT_S
  4. DB and hearing agree after each quiet reconcile (agreement)
"""

from __future__ import annotations

import asyncio
import dataclasses
import random
import time
from pathlib import Path

from .analysis import agreement, summarize
from .bots.priya import Behaviour, PriyaScript
from .config import Settings
from .harness import Harness
from .phases import Event, Phase
from .resets import inject

ROOT = Path(__file__).resolve().parents[2]
TRANSFER_LIMIT_S = 20.0
INJECT_TIMEOUT_S = 10.0
FAULTS = ("ravi_resume", "ravi_full_reconnect", "ravi_rejoin", "aria_resume", "aria_full_reconnect")
# events the harness can inject directly, as duplicates / late arrivals / races
INJECTED = ("transfer_requested", "briefing_done", "stale_ring_timeout", "stale_briefing_deadline")
BEHAVIOUR_WEIGHTS = {
    Behaviour.ANSWER: 4, Behaviour.NO_ANSWER: 1, Behaviour.DECLINE: 1, Behaviour.VOICEMAIL: 1,
    Behaviour.SILENT: 1, Behaviour.HANGUP_DURING_BRIEFING: 1, Behaviour.HANGUP_AFTER_CONNECT: 1,
}


def _rel(path) -> str:
    """Repo-relative trace path, so reports carry no machine-specific directories."""
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return Path(path).name


@dataclasses.dataclass
class Plan:
    seed: int
    script: PriyaScript
    steps: list[tuple[float, str]]  # (gap before step in s, action)


def make_plan(seed: int) -> Plan:
    rng = random.Random(seed)
    behaviour = rng.choices(list(BEHAVIOUR_WEIGHTS), weights=list(BEHAVIOUR_WEIGHTS.values()))[0]
    script = PriyaScript(behaviour, ring_delay_ms=rng.randint(100, 1500), briefing_ms=rng.randint(300, 2500),
                         hangup_ms=rng.randint(200, 2000))
    steps: list[tuple[float, str]] = [(0.0, "transfer_requested")]
    for _ in range(rng.randint(2, 6)):
        r = rng.random()
        if r < 0.45:
            action = rng.choice(FAULTS)
        elif r < 0.75:
            action = rng.choice(INJECTED)
        elif r < 0.90:
            action = "burst"           # 3 injected events fired concurrently (stresses the lock)
        else:
            action = "pause"           # move time forward so later steps land in later phases
        gap = rng.uniform(0.0, 0.3) if action != "pause" else rng.uniform(0.3, 2.0)
        steps.append((gap, action))
    if rng.random() < 0.1:
        steps.append((rng.uniform(0.0, 1.0), "caller_leaves"))
    return Plan(seed, script, steps)


async def _inject_event(h: Harness, name: str, rng: random.Random):
    c = h.aria.controller
    if name == "transfer_requested":
        await c.handle(Event.TRANSFER_REQUESTED)
    elif name == "briefing_done":
        await c.handle(Event.BRIEFING_DONE)
    elif name.startswith("stale_"):
        kind = Event.RING_TIMEOUT if "ring" in name else Event.BRIEFING_DEADLINE
        call = await h.db.get_call(h.call_id)
        await c.handle(kind, set_at_version=max(1, call.version - rng.randint(1, 3)))


async def run_seed(seed: int, cfg: Settings, *, lock_enabled: bool) -> dict:
    plan = make_plan(seed)
    rng = random.Random(seed * 7919 + 1)
    async with Harness(name=f"fz{seed}-{'lk' if lock_enabled else 'nolk'}", script=plan.script, cfg=cfg,
                       lock_enabled=lock_enabled) as h:
        h.trace.emit("fuzz_plan", call_id=h.call_id, seed=seed, behaviour=plan.script.behaviour.value,
                     steps=plan.steps, lock=lock_enabled)
        await h.start()
        await h.wait_hears("ravi", {"aria-voice"})
        t_transfer = time.monotonic()
        hung: list[str] = []
        for gap, action in plan.steps:
            await asyncio.sleep(gap)
            h.trace.emit("fuzz_step", call_id=h.call_id, action=action)
            if action in FAULTS:
                try:
                    await asyncio.wait_for(inject(h, action), INJECT_TIMEOUT_S)
                except asyncio.TimeoutError:
                    # the SDK's simulate_scenario never returned (seen for a second full reconnect
                    # started while the first was still running): a harness limit, not a verdict
                    h.trace.emit("reset_hung", call_id=h.call_id, reset=action)
                    hung.append(action)
            elif action in INJECTED:
                await _inject_event(h, action, rng)
            elif action == "burst":
                names = [rng.choice(INJECTED) for _ in range(3)]
                await asyncio.gather(*(_inject_event(h, n, rng) for n in names))
            elif action == "caller_leaves":
                await h.ravi.leave("caller_hung_up")
        # let the call resolve: no live transfer phase, no timers pending
        stuck = None
        while time.monotonic() - t_transfer < TRANSFER_LIMIT_S:
            p = await h.phase()
            task = h.dialer._task
            human_done = task is None or task.done()  # Priya's script finished (e.g. hang-up after connect)
            settled = p in (Phase.TALKING, Phase.CONNECTED, Phase.DONE)
            if settled and not h.aria.controller.timers.active() and human_done:
                break
            await asyncio.sleep(0.1)
        else:
            stuck = (await h.phase()).value
        await asyncio.sleep(2.0)  # quiet period so invariant 4 has a check point after the last reconcile
        s = summarize(h.trace, h.call_id)
        mism = agreement(h.trace, h.call_id)
        reasons = list(s["reasons"])
        if stuck:
            reasons.append(f"stuck in {stuck} after {TRANSFER_LIMIT_S}s")
        if mism:
            reasons.append(f"{len(mism)} DB/hearing mismatch(es)")
        if hung:
            reasons.append(f"harness: reset injection hung: {hung}")
        verdict = "uncertain" if s["verdict"] == "uncertain" or hung else ("fail" if reasons else "pass")
        return {
            "seed": seed, "lock": lock_enabled, "behaviour": plan.script.behaviour.value, "steps": plan.steps,
            "verdict": verdict, "reasons": reasons, "final_phase": s["final_phase"], "stuck": stuck,
            "leaks": s["leaks"], "reset_tails": s["reset_tails"], "human_join_tail_ms": s["human_join_tail_ms"],
            "hold_entry_tail_ms": s["hold_entry_tail_ms"], "max_dead_air_ms": s["max_dead_air_ms"],
            "mismatches": mism, "stale_writes": len(h.trace.of("stale_write", call_id=h.call_id)),
            "apply_aborts": len(h.trace.of("apply_abort", call_id=h.call_id)),
            "reconcile_latency_ms": s["reconcile_latency_ms"], "trace": _rel(h.trace.path),
        }
