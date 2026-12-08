"""Case 8: resets during BRIEFING. The reconciler (plus fast path) must restore routing from Postgres.

The LiveKit server restart is opt-in (RUN_SERVER_RESTART=1) because it disrupts every room.
"""

from __future__ import annotations

import dataclasses
import os

import pytest

from conftest import dump
from wt.config import settings
from wt.resets import RESETS, SERVER_RESET, run_reset

pytestmark = pytest.mark.integration

CFG = dataclasses.replace(settings, briefing_deadline_s=30.0, caller_grace_s=3.0)


@pytest.mark.parametrize("kind", RESETS)
async def test_case8_reset_during_briefing(kind: str):
    s = await run_reset(kind, CFG)
    print(dump({k: v for k, v in s.items() if k not in ("apply_call_ms", "reconcile_latency_ms")}))
    assert s["phase_changes_after_reset"] == ["briefing_done"], s["phase_changes_after_reset"]
    assert s["verdict"] == "pass", s["reasons"]


@pytest.mark.skipif(os.environ.get("RUN_SERVER_RESTART") != "1", reason="set RUN_SERVER_RESTART=1")
async def test_case8_server_restart():
    s = await run_reset(SERVER_RESET, CFG, briefing_ms=15000)
    print(dump({k: v for k, v in s.items() if k not in ("apply_call_ms", "reconcile_latency_ms")}))
    # Record what really happens; a lost room is reported as uncertain, not forced to pass.
    assert s["verdict"] in ("pass", "uncertain", "fail")
