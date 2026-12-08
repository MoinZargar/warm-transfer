"""A few fuzz seeds as a regression test. The full run and the lock experiment use scripts/run_fuzz.py."""

import dataclasses

import pytest

from wt.config import settings
from wt.fuzz import make_plan, run_seed

CFG = dataclasses.replace(settings, ring_timeout_s=3.0, briefing_deadline_s=3.0, caller_grace_s=1.5)


def test_plans_are_deterministic():
    assert make_plan(42) == make_plan(42)
    assert make_plan(42) != make_plan(43)


# Seeds that passed in every recorded fuzz run (both lock arms, reports/fuzz/) and have no two resets
# within 1 s of each other. Back-to-back resets are a documented dead-air limit (see the fuzzer
# findings): seed 1, for example, passes on the host but went over 500 ms inside the Docker runner.
# Together these cover answer, no answer, decline, both hang-ups, every reset kind but
# aria_full_reconnect, bursts, stale timers and the caller leaving.
STABLE_SEEDS = [4, 11, 20, 35, 46]


@pytest.mark.integration
@pytest.mark.parametrize("seed", STABLE_SEEDS)
async def test_fuzz_seed(seed: int):
    r = await run_seed(seed, CFG, lock_enabled=True)
    assert r["verdict"] == "pass", (r["reasons"], r["steps"], r["trace"])
