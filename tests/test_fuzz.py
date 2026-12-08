"""A few fuzz seeds as a regression test. The full run and the lock experiment use scripts/run_fuzz.py."""

import dataclasses

import pytest

from wt.config import settings
from wt.fuzz import make_plan, run_seed

CFG = dataclasses.replace(settings, ring_timeout_s=3.0, briefing_deadline_s=3.0, caller_grace_s=1.5)


def test_plans_are_deterministic():
    assert make_plan(42) == make_plan(42)
    assert make_plan(42) != make_plan(43)


@pytest.mark.integration
@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_fuzz_seed(seed: int):
    r = await run_seed(seed, CFG, lock_enabled=True)
    assert r["verdict"] == "pass", (r["reasons"], r["steps"], r["trace"])
