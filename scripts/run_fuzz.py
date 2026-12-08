"""Seeded fuzzer + lock experiment.

  PYTHONPATH=scripts .venv/Scripts/python -u scripts/run_fuzz.py --seeds 1-50 --lock both
Writes reports/fuzz/<utc>-fuzz.json. Periodic reconcile is stretched to 60 s in BOTH arms so it
cannot silently repair a stale state and hide a difference between lock on and lock off.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from run_happy import machine, stats

from wt.config import settings
from wt.fuzz import run_seed

ROOT = Path(__file__).resolve().parents[1]


def parse_seeds(spec: str) -> list[int]:
    out = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        out += list(range(int(a), int(b or a) + 1))
    return out


def arm_summary(runs: list[dict]) -> dict:
    return {
        "n": len(runs),
        "verdicts": {v: sum(r["verdict"] == v for r in runs) for v in ("pass", "fail", "uncertain")},
        "runs_with_leak": sum(bool(r.get("leaks")) for r in runs),
        "runs_with_mismatch": sum(bool(r.get("mismatches")) for r in runs),
        "mismatches": sum(len(r.get("mismatches", [])) for r in runs),
        "stuck": sum(bool(r.get("stuck")) for r in runs),
        "stale_writes": sum(r.get("stale_writes", 0) for r in runs),
        "apply_aborts": sum(r.get("apply_aborts", 0) for r in runs),
        "reset_tail_ms": stats([x["dur_ms"] for r in runs for x in r.get("reset_tails", [])]),
        "human_join_tail_ms": stats([x for r in runs for x in r.get("human_join_tail_ms", [])]),
        "max_dead_air_ms": stats([r["max_dead_air_ms"] for r in runs if r.get("max_dead_air_ms") is not None]),
        "reconcile_latency_ms": stats([x for r in runs for x in r.get("reconcile_latency_ms", [])]),
        "failing_seeds": [(r["seed"], r["reasons"]) for r in runs if r["verdict"] != "pass"],
    }


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="1-50")
    ap.add_argument("--lock", choices=["on", "off", "both"], default="both")
    args = ap.parse_args()
    cfg = dataclasses.replace(settings, ring_timeout_s=3.0, briefing_deadline_s=3.0, caller_grace_s=1.5,
                              periodic_reconcile_s=60.0)
    arms = {"on": [True], "off": [False], "both": [True, False]}[args.lock]
    runs = []
    for seed in parse_seeds(args.seeds):
        for lock in arms:
            t = time.monotonic()
            try:
                r = await asyncio.wait_for(run_seed(seed, cfg, lock_enabled=lock), 90)
            except Exception as e:
                r = {"seed": seed, "lock": lock, "verdict": "uncertain", "reasons": [f"{type(e).__name__}: {e}"]}
            runs.append(r)
            print(json.dumps({"seed": seed, "lock": lock, "verdict": r["verdict"], "reasons": r["reasons"],
                              "behaviour": r.get("behaviour"), "final": r.get("final_phase"),
                              "secs": round(time.monotonic() - t, 1)}), flush=True)
    report = {
        "started_utc": datetime.now(timezone.utc).isoformat(), "machine": machine(),
        "config": {"seeds": args.seeds, "lock": args.lock, "periodic_reconcile_s": cfg.periodic_reconcile_s,
                   "ring_timeout_s": cfg.ring_timeout_s, "briefing_deadline_s": cfg.briefing_deadline_s,
                   "fast_path": cfg.fast_path},
        "lock_on": arm_summary([r for r in runs if r["lock"]]),
        "lock_off": arm_summary([r for r in runs if not r["lock"]]),
        "runs": runs,
    }
    out = ROOT / "reports" / "fuzz"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-fuzz.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps({k: report[k] for k in ("lock_on", "lock_off")}, indent=1, default=str))
    print("wrote", path)


if __name__ == "__main__":
    asyncio.run(main())
