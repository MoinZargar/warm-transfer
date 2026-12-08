"""Case 8: reset during BRIEFING (the dangerous moment: Aria is briefing Priya, Ravi is on hold).

Each run: start a transfer, wait until BRIEFING is applied and Ravi hears only hold music,
inject one reset, then let Priya put him through. The trace shows whether Ravi heard the
briefing (aria-voice) or Priya after the reset, and for how long.
"""

from __future__ import annotations

import asyncio
import subprocess
import time

from livekit import rtc

from .analysis import summarize
from .bots.priya import Behaviour, PriyaScript
from .config import Settings
from .harness import Harness
from .phases import Event, Phase

RESETS = ("ravi_resume", "ravi_full_reconnect", "ravi_rejoin", "aria_resume", "aria_full_reconnect")
SERVER_RESET = "server_restart"


async def inject(h: Harness, kind: str):
    h.mark_reset(kind)
    if kind == "ravi_resume":
        await h.ravi.room.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_SIGNAL_RECONNECT)
    elif kind == "ravi_full_reconnect":
        await h.ravi.room.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_FULL_RECONNECT)
    elif kind == "ravi_rejoin":
        await h.ravi.rejoin()
    elif kind == "aria_resume":
        await h.aria.room.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_SIGNAL_RECONNECT)
    elif kind == "aria_full_reconnect":
        await h.aria.room.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_FULL_RECONNECT)
    elif kind == SERVER_RESET:
        await asyncio.to_thread(subprocess.run, ["docker", "compose", "restart", "livekit"],
                                capture_output=True, timeout=120)
    else:
        raise ValueError(kind)
    h.trace.emit("reset_done", call_id=h.call_id, reset=kind)


async def run_reset(kind: str, cfg: Settings, *, briefing_ms: int = 5000, settle_s: float = 1.5) -> dict:
    script = PriyaScript(Behaviour.ANSWER, ring_delay_ms=500, briefing_ms=briefing_ms)
    async with Harness(name=f"c8-{kind.replace('_', '-')}", script=script, cfg=cfg) as h:
        await h.start()
        await h.wait_hears("ravi", {"aria-voice"})
        await h.aria.controller.handle(Event.TRANSFER_REQUESTED)
        await h.wait_phase(Phase.BRIEFING)
        await h.wait_hears("ravi", {"hold-music"})
        await h.wait_hears("aria", {"priya-voice"})
        t = time.monotonic()
        await inject(h, kind)
        out: dict = {"reset": kind, "inject_s": round(time.monotonic() - t, 3)}
        try:
            await h.wait_phase(Phase.CONNECTED, timeout=15)
            await h.wait_hears("ravi", {"priya-voice"}, timeout=10)
            await asyncio.sleep(settle_s)
        except TimeoutError as e:
            out["timeout"] = str(e)
        s = summarize(h.trace, h.call_id, expect_final=Phase.CONNECTED)
        if "timeout" in out:
            s["reasons"].append(out["timeout"])
            if s["verdict"] == "pass":
                s["verdict"] = "fail"
        s.update(out)
        s["phase_changes_after_reset"] = [
            r["event"] for r in h.trace.of("transition", call_id=h.call_id)
            if r["t_ms"] > h.trace.of("reset", call_id=h.call_id)[0]["t_ms"]]
        return s
