"""Run the happy path N times and write a report from the traces.

  .venv/Scripts/python scripts/run_happy.py --n 10 --fast-path 1
Writes reports/happy-path/<utc>-happy-fp<0|1>.json
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import platform
import statistics
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from wt.analysis import summarize
from wt.bots.priya import Behaviour, PriyaScript
from wt.config import settings
from wt.harness import Harness
from wt.phases import Event, Phase

ROOT = Path(__file__).resolve().parents[1]


async def one(cfg, i: int) -> dict:
    async with Harness(name="happy", script=PriyaScript(Behaviour.ANSWER, ring_delay_ms=500, briefing_ms=2000),
                       cfg=cfg) as h:
        await h.start()
        await h.wait_hears("ravi", {"aria-voice"})
        await h.aria.controller.handle(Event.TRANSFER_REQUESTED)
        await h.wait_phase(Phase.CONNECTED, timeout=15)
        await h.wait_hears("ravi", {"priya-voice"})
        await asyncio.sleep(1.0)
        s = summarize(h.trace, h.call_id, expect_final=Phase.CONNECTED)
        s["i"] = i
        s["ravi_subscribed_to_priya_while_private"] = any(
            r["listener"] == "ravi" and r["track"] == "priya-voice" and r["ev"] == "subscribed"
            and r["t_ms"] < next(t["t_ms"] for t in h.trace.of("transition", call_id=h.call_id, to="CONNECTED"))
            for r in h.trace.of("sub_event", call_id=h.call_id))
        s["fast_path_ms"] = [r["latency_ms"] for r in h.trace.of("fast_path", call_id=h.call_id)]
        return s


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))], 1)


def stats(xs: list[float]) -> dict:
    return {"n": len(xs), "p50": pct(xs, 0.5), "p95": pct(xs, 0.95), "max": round(max(xs), 1) if xs else None}


def machine() -> dict:
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as e:
            return f"err: {e}"
    return {"os": platform.platform(), "cpu": platform.processor(), "python": platform.python_version(),
            "docker": run(["docker", "version", "--format", "{{.Server.Version}}"]),
            "livekit_server": run(["docker", "compose", "exec", "-T", "livekit", "/livekit-server", "--version"])}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--fast-path", type=int, default=1)
    args = ap.parse_args()
    cfg = dataclasses.replace(settings, fast_path=bool(args.fast_path))
    runs = []
    for i in range(args.n):
        t = time.monotonic()
        try:
            s = await asyncio.wait_for(one(cfg, i), 60)
        except Exception as e:
            s = {"i": i, "verdict": "uncertain", "reasons": [f"{type(e).__name__}: {e}"]}
        runs.append(s)
        print(json.dumps({"i": i, "fp": args.fast_path, "verdict": s["verdict"], "reasons": s["reasons"],
                          "leak_ms": [lk["dur_ms"] for lk in s.get("leaks", [])],
                          "dead_air_max": s.get("max_dead_air_ms"), "secs": round(time.monotonic() - t, 1)}),
              flush=True)
    leak_ms = [lk["dur_ms"] for s in runs for lk in s.get("leaks", [])]
    report = {
        "started_utc": datetime.now(timezone.utc).isoformat(), "machine": machine(),
        "config": {"fast_path": cfg.fast_path, "reconcile_lock": cfg.reconcile_lock},
        "verdicts": {v: sum(s["verdict"] == v for s in runs) for v in ("pass", "fail", "uncertain")},
        "runs_with_leak": sum(bool(s.get("leaks")) for s in runs),
        "leak_ms": stats(leak_ms),
        "hold_entry_tail_ms": stats([x for s in runs for x in s.get("hold_entry_tail_ms", [])]),
        "human_join_tail_ms": stats([x for s in runs for x in s.get("human_join_tail_ms", [])]),
        "runs_with_human_join_tail": sum(bool(s.get("human_join_tail_ms")) for s in runs),
        "max_dead_air_ms": stats([s["max_dead_air_ms"] for s in runs if "max_dead_air_ms" in s]),
        "reconcile_latency_ms": stats([x for s in runs for x in s.get("reconcile_latency_ms", [])]),
        "apply_call_ms": stats([x for s in runs for x in s.get("apply_call_ms", [])]),
        "fast_path_ms": stats([x for s in runs for x in s.get("fast_path_ms", [])]),
        "stream_anomaly_runs": sum(bool(s.get("stream_anomalies")) for s in runs),
        "runs": runs,
    }
    out = ROOT / "reports" / "happy-path"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-happy-fp{args.fast_path}.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=1))
    print("wrote", path)


if __name__ == "__main__":
    asyncio.run(main())
