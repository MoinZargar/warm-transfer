"""Run each case-8 reset N times during BRIEFING and write a report from the traces.

  .venv/Scripts/python -u scripts/run_resets.py --n 10 [--kinds ravi_rejoin aria_full_reconnect] [--fast-path 1]
Writes reports/resets/<utc>-resets-fp<0|1>.json
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from run_happy import machine, stats  # same folder

from wt.config import settings
from wt.resets import RESETS, run_reset

ROOT = Path(__file__).resolve().parents[1]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--kinds", nargs="*", default=list(RESETS))
    ap.add_argument("--fast-path", type=int, default=1)
    args = ap.parse_args()
    cfg = dataclasses.replace(settings, briefing_deadline_s=30.0, caller_grace_s=3.0, fast_path=bool(args.fast_path))
    runs = []
    for kind in args.kinds:
        for i in range(args.n):
            t = time.monotonic()
            try:
                s = await asyncio.wait_for(run_reset(kind, cfg), 90)
            except Exception as e:
                s = {"reset": kind, "verdict": "uncertain", "reasons": [f"{type(e).__name__}: {e}"]}
            s["i"] = i
            runs.append(s)
            print(json.dumps({"reset": kind, "i": i, "verdict": s["verdict"], "reasons": s["reasons"],
                              "reset_tail_ms": [x["dur_ms"] for x in s.get("reset_tails", [])],
                              "reset_tail_tracks": [x["tracks"] for x in s.get("reset_tails", [])],
                              "leaks": len(s.get("leaks", [])), "dead_air_max": s.get("max_dead_air_ms"),
                              "after": s.get("phase_changes_after_reset"), "secs": round(time.monotonic() - t, 1)}),
                  flush=True)
    by_kind = {}
    for kind in args.kinds:
        rs = [s for s in runs if s["reset"] == kind]
        by_kind[kind] = {
            "verdicts": {v: sum(s["verdict"] == v for s in rs) for v in ("pass", "fail", "uncertain")},
            "runs_with_exposure": sum(bool(s.get("reset_tails") or s.get("leaks")) for s in rs),
            "reset_tail_ms": stats([x["dur_ms"] for s in rs for x in s.get("reset_tails", [])]),
            "leaks": sum(len(s.get("leaks", [])) for s in rs),
            "max_dead_air_ms": stats([s["max_dead_air_ms"] for s in rs if "max_dead_air_ms" in s]),
            "reconcile_latency_ms": stats([x for s in rs for x in s.get("reconcile_latency_ms", [])]),
        }
    report = {"started_utc": datetime.now(timezone.utc).isoformat(), "machine": machine(),
              "config": {"fast_path": cfg.fast_path, "reconcile_lock": cfg.reconcile_lock, "n": args.n},
              "by_kind": by_kind, "runs": runs}
    out = ROOT / "reports" / "resets"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-resets-fp{args.fast_path}.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps(by_kind, indent=1))
    print("wrote", path)


if __name__ == "__main__":
    asyncio.run(main())
