"""Happy path end to end with tone bots: TALKING -> HOLD -> DIALING -> BRIEFING -> CONNECTED."""

import asyncio

import pytest

from conftest import dump
from wt.analysis import summarize
from wt.bots.priya import Behaviour, PriyaScript
from wt.harness import Harness
from wt.phases import Event, Phase

pytestmark = pytest.mark.integration


async def test_happy_path():
    async with Harness(name="happy", script=PriyaScript(Behaviour.ANSWER, ring_delay_ms=500, briefing_ms=2000)) as h:
        await h.start()
        await h.wait_hears("ravi", {"aria-voice"})            # TALKING: Ravi hears Aria only
        await h.wait_hears("aria", {"ravi-voice"})

        await h.aria.controller.handle(Event.TRANSFER_REQUESTED)
        await h.wait_phase(Phase.BRIEFING, timeout=10)
        await h.wait_hears("ravi", {"hold-music"})
        await h.wait_hears("aria", {"priya-voice"})
        await h.wait_hears("priya", {"aria-voice"})

        await h.wait_phase(Phase.CONNECTED, timeout=10)
        await h.wait_hears("ravi", {"priya-voice"})
        await h.wait_hears("priya", {"ravi-voice"})
        await h.wait_hears("aria", set())                       # parked: hears nobody
        await asyncio.sleep(1.0)

        s = summarize(h.trace, h.call_id, expect_final=Phase.CONNECTED)
        print(dump(s))
        assert [p for _, p in s["phases"]] == ["TALKING", "HOLD", "DIALING", "BRIEFING", "CONNECTED"]
        assert s["verdict"] == "pass", s["reasons"]
        rows = await h.db.transitions(h.call_id)
        assert [r["event"] for r in rows] == ["transfer_requested", "dial_started", "human_answered", "briefing_done"]
        assert [r["version"] for r in rows] == [2, 3, 4, 5]
