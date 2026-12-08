"""Failure cases 1-7 end to end with tone bots. Each case must resolve so Ravi ends with Aria or a human.

Case 8 (resets) lives in its own tests. Timer values are shortened so the suite runs quickly.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from conftest import dump
from wt.analysis import summarize
from wt.bots.priya import Behaviour, PriyaScript
from wt.config import settings
from wt.harness import Harness
from wt.phases import Event, Phase
from wt.tracks import snapshot

pytestmark = pytest.mark.integration

CFG = dataclasses.replace(settings, ring_timeout_s=3.0, briefing_deadline_s=3.0, caller_grace_s=1.5)


async def events(h: Harness) -> list[str]:
    return [r["event"] for r in await h.db.transitions(h.call_id)]


async def priya_present(h: Harness) -> bool:
    return "priya" in (await snapshot(h.lk, h.call_id, h.ids)).present


async def start_transfer(h: Harness):
    await h.start()
    await h.wait_hears("ravi", {"aria-voice"})
    await h.aria.controller.handle(Event.TRANSFER_REQUESTED)


async def expect_back_with_aria(h: Harness, expected_events: list[str]):
    """Cancel/handback: TALKING again, Ravi hears Aria, Aria hears Ravi, Priya removed."""
    await h.wait_phase(Phase.TALKING, timeout=10)
    await h.wait_hears("ravi", {"aria-voice"})
    await h.wait_hears("aria", {"ravi-voice"})
    await asyncio.sleep(0.5)
    assert not await priya_present(h)
    assert await events(h) == expected_events
    s = summarize(h.trace, h.call_id, expect_final=Phase.TALKING)
    print(dump(s))
    assert s["verdict"] == "pass", s["reasons"]
    return s


# ---------------------------------------------------------------- case 1: no answer / decline

async def test_case1_no_answer_ring_timeout():
    async with Harness(name="c1-noanswer", script=PriyaScript(Behaviour.NO_ANSWER), cfg=CFG) as h:
        await start_transfer(h)
        await h.wait_phase(Phase.DIALING)
        await expect_back_with_aria(h, ["transfer_requested", "dial_started", "ring_timeout"])
        assert not h.trace.of("bot", call_id=h.call_id, who="priya", ev="joined")


async def test_case1_decline():
    async with Harness(name="c1-decline", script=PriyaScript(Behaviour.DECLINE), cfg=CFG) as h:
        await start_transfer(h)
        await expect_back_with_aria(h, ["transfer_requested", "dial_started", "human_answered", "human_declined"])


# ---------------------------------------------------------------- case 2: voicemail

async def test_case2_voicemail():
    async with Harness(name="c2-voicemail", script=PriyaScript(Behaviour.VOICEMAIL), cfg=CFG) as h:
        await start_transfer(h)
        await expect_back_with_aria(h, ["transfer_requested", "dial_started", "human_answered", "human_voicemail"])


# ---------------------------------------------------------------- case 3: silent human

async def test_case3_silent_human_briefing_deadline():
    async with Harness(name="c3-silent", script=PriyaScript(Behaviour.SILENT), cfg=CFG) as h:
        await start_transfer(h)
        await h.wait_phase(Phase.BRIEFING)
        await expect_back_with_aria(h, ["transfer_requested", "dial_started", "human_answered", "briefing_deadline"])
        ignored = h.trace.of("ignored", call_id=h.call_id, event="ring_timeout")
        assert not ignored or all(r["reason"] == "stale timer" for r in ignored)


# ---------------------------------------------------------------- case 4: hang-up during briefing

async def test_case4_hangup_during_briefing():
    script = PriyaScript(Behaviour.HANGUP_DURING_BRIEFING, hangup_ms=1000)
    async with Harness(name="c4-hangup-brief", script=script, cfg=CFG) as h:
        await start_transfer(h)
        await h.wait_phase(Phase.BRIEFING)
        await expect_back_with_aria(h, ["transfer_requested", "dial_started", "human_answered", "human_left"])


# ---------------------------------------------------------------- case 5: hang-up after connect

async def test_case5_hangup_after_connect_handback():
    script = PriyaScript(Behaviour.HANGUP_AFTER_CONNECT, briefing_ms=1500, hangup_ms=1500)
    async with Harness(name="c5-hangup-conn", script=script, cfg=CFG) as h:
        await start_transfer(h)
        await h.wait_phase(Phase.CONNECTED)
        await h.wait_hears("ravi", {"priya-voice"})
        await expect_back_with_aria(
            h, ["transfer_requested", "dial_started", "human_answered", "briefing_done", "human_left"])
        assert not h.aria.controller.parked


# ---------------------------------------------------------------- case 6: connect step fails

async def test_case6_connect_fails():
    fired = []

    def fail_once(phase: Phase, stage: int, listener: str):
        if phase == Phase.CONNECTED and stage == 2 and not fired:
            fired.append((phase, stage, listener))
            raise RuntimeError("injected: connect step failed")

    script = PriyaScript(Behaviour.ANSWER, briefing_ms=1500)
    async with Harness(name="c6-connect-fail", script=script, cfg=CFG, fail_hook=fail_once) as h:
        await start_transfer(h)
        await expect_back_with_aria(
            h, ["transfer_requested", "dial_started", "human_answered", "briefing_done", "connect_failed"])
        assert fired
        assert h.trace.of("reconcile_error", call_id=h.call_id, phase="CONNECTED")


# ---------------------------------------------------------------- case 7: caller leaves

@pytest.mark.parametrize("leave_in", [Phase.TALKING, Phase.DIALING, Phase.BRIEFING, Phase.CONNECTED])
async def test_case7_caller_leaves(leave_in: Phase):
    # ring_delay keeps Priya away long enough to leave during DIALING; briefing long enough for BRIEFING
    script = PriyaScript(Behaviour.ANSWER, ring_delay_ms=1500 if leave_in == Phase.DIALING else 500,
                         briefing_ms=4000 if leave_in == Phase.BRIEFING else 1500)
    async with Harness(name=f"c7-left-{leave_in.value.lower()}", script=script, cfg=CFG) as h:
        await h.start()
        await h.wait_hears("ravi", {"aria-voice"})
        if leave_in != Phase.TALKING:
            await h.aria.controller.handle(Event.TRANSFER_REQUESTED)
            await h.wait_phase(leave_in)
            await asyncio.sleep(0.3)
        await h.ravi.leave("caller_hung_up")
        await h.wait_phase(Phase.DONE, timeout=10)
        await asyncio.sleep(0.5)
        evs = await events(h)
        assert evs[-1] == "caller_left"
        ended = h.trace.of("call_ended", call_id=h.call_id)
        assert ended and ended[0]["room_deleted"]
        assert not h.aria.controller.timers.active()
        s = summarize(h.trace, h.call_id, expect_final=Phase.DONE)
        print(dump(s))
        assert s["verdict"] == "pass", s["reasons"]


# ---------------------------------------------------------------- stale timer is ignored

async def test_stale_ring_timer_is_ignored():
    """A ring timer set at DIALING must not cancel a transfer after the human answered."""
    cfg = dataclasses.replace(CFG, ring_timeout_s=1.0)
    script = PriyaScript(Behaviour.ANSWER, ring_delay_ms=500, briefing_ms=2500)
    async with Harness(name="stale-timer", script=script, cfg=cfg) as h:
        await start_transfer(h)
        await h.wait_phase(Phase.BRIEFING)
        dialing = next(r for r in h.trace.of("transition", call_id=h.call_id) if r["to"] == "DIALING")
        await h.aria.controller._on_timer(Event.RING_TIMEOUT.value, dialing["version"])  # a late fire
        assert await h.phase() == Phase.BRIEFING
        assert h.trace.of("ignored", call_id=h.call_id, event="ring_timeout", reason="stale timer")
        await h.wait_phase(Phase.CONNECTED)
        await h.wait_hears("ravi", {"priya-voice"})
        await asyncio.sleep(1.0)
        s = summarize(h.trace, h.call_id, expect_final=Phase.CONNECTED)
        assert s["verdict"] == "pass", s["reasons"]
