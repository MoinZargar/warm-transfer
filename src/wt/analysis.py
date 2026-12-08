"""Invariants and metrics, computed only from the trace.

Privacy: while the phase is HOLD, DIALING or BRIEFING, Ravi's probe must never contain
aria-voice (1000 Hz) or priya-voice (700 Hz). One exception is classified separately rather than
hidden: the short tail of Aria's voice right after TALKING -> HOLD (in the real system that is Aria
saying "please hold", not the briefing; with tones, Aria's tone never stops). It is reported as
hold_entry_tail_ms and must stay under HOLD_ENTRY_BUDGET_MS. Any other exposure is a leak.

Dead air: while the call is live, Ravi's probe must never be empty for longer than DEAD_AIR_MS.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .bots.probe import WINDOW_MS
from .phases import PRIVATE, Phase, routing_for
from .trace import Trace

DEAD_AIR_MS = 500.0
HOLD_ENTRY_BUDGET_MS = 300.0
PRIVATE_TRACKS = {"aria-voice", "priya-voice"}


@dataclass
class Interval:
    start: float
    end: float
    phase: str
    kind: str = ""
    tracks: list[str] = field(default_factory=list)

    @property
    def dur_ms(self) -> float:
        return round(self.end - self.start + WINDOW_MS, 1)


def timeline(trace: Trace, call_id: str) -> list[tuple[float, Phase]]:
    out = [(r["t_ms"], Phase(r["phase"])) for r in trace.of("call_created", call_id=call_id)]
    out += [(r["t_ms"], Phase(r["to"])) for r in trace.of("transition", call_id=call_id)]
    return sorted(out)


def phase_at(tl: list[tuple[float, Phase]], t: float) -> Phase | None:
    cur = None
    for ts, p in tl:
        if ts <= t:
            cur = p
        else:
            break
    return cur


def probes(trace: Trace, call_id: str, listener: str) -> list[tuple[float, set[str]]]:
    return [(r["t_ms"], set(r["hears"])) for r in trace.of("probe", call_id=call_id, listener=listener)]


def _runs(samples: list[tuple[float, bool, Phase | None, list[str]]]) -> list[Interval]:
    out: list[Interval] = []
    cur: Interval | None = None
    for t, bad, ph, tracks in samples:
        if bad:
            if cur is None:
                cur = Interval(t, t, ph.value if ph else "?", tracks=list(tracks))
            else:
                cur.end = t
                cur.tracks = sorted(set(cur.tracks) | set(tracks))
        elif cur is not None:
            out.append(cur)
            cur = None
    if cur is not None:
        out.append(cur)
    return out


def privacy(trace: Trace, call_id: str) -> list[Interval]:
    tl = timeline(trace, call_id)
    hold_entries = [r["t_ms"] for r in trace.of("transition", call_id=call_id, to="HOLD")]
    samples = []
    for t, hears in probes(trace, call_id, "ravi"):
        ph = phase_at(tl, t)
        bad_tracks = sorted(hears & PRIVATE_TRACKS)
        samples.append((t, bool(ph in PRIVATE and bad_tracks), ph, bad_tracks))
    out = _runs(samples)
    for iv in out:
        tail = any(0 <= iv.start - h <= HOLD_ENTRY_BUDGET_MS for h in hold_entries) and iv.tracks == ["aria-voice"]
        iv.kind = "hold_entry_tail" if tail else "leak"
    return out


def dead_air(trace: Trace, call_id: str) -> list[Interval]:
    """Empty-probe runs for Ravi while the call is live, from the first time he heard anything."""
    tl = timeline(trace, call_id)
    ps = probes(trace, call_id, "ravi")
    first = next((t for t, h in ps if h), None)
    if first is None:
        return []
    samples = []
    for t, hears in ps:
        if t < first:
            continue
        ph = phase_at(tl, t)
        samples.append((t, ph is not None and ph != Phase.DONE and not hears, ph, []))
    out = _runs(samples)
    for iv in out:
        iv.kind = "dead_air"
    return out


def final_hearing(trace: Trace, call_id: str, listener: str, window_ms: float = 1000) -> set[str]:
    ps = probes(trace, call_id, listener)
    if not ps:
        return set()
    end = ps[-1][0]
    heard: set[str] = set()
    for t, h in ps:
        if t >= end - window_ms:
            heard |= h
    return heard


def transition_gaps(trace: Trace, call_id: str, after_ms: float = 2000) -> list[dict]:
    """For each transition, the longest empty-probe run for Ravi in the next after_ms."""
    gaps = dead_air(trace, call_id)
    out = []
    for r in trace.of("transition", call_id=call_id):
        t = r["t_ms"]
        inside = [g.dur_ms for g in gaps if t <= g.start <= t + after_ms]
        out.append({"from": r["from"], "to": r["to"], "t_ms": t, "max_gap_ms": max(inside) if inside else 0.0})
    return out


def summarize(trace: Trace, call_id: str, *, expect_final: Phase | None = None) -> dict:
    priv = privacy(trace, call_id)
    leaks = [iv for iv in priv if iv.kind == "leak"]
    tails = [iv for iv in priv if iv.kind == "hold_entry_tail"]
    gaps = dead_air(trace, call_id)
    tl = timeline(trace, call_id)
    final_phase = tl[-1][1] if tl else None
    ravi_final = final_hearing(trace, call_id, "ravi")
    expected = set(routing_for(final_phase)["ravi"]) if final_phase and final_phase != Phase.DONE else None
    has_probe = bool(probes(trace, call_id, "ravi"))
    reasons = []
    if not has_probe:
        reasons.append("no probe data")
    if leaks:
        reasons.append(f"{len(leaks)} privacy leak(s)")
    if any(iv.dur_ms > HOLD_ENTRY_BUDGET_MS for iv in tails):
        reasons.append("hold-entry tail over budget")
    if any(g.dur_ms > DEAD_AIR_MS for g in gaps):
        reasons.append(f"dead air over {DEAD_AIR_MS} ms")
    if expect_final is not None and final_phase != expect_final:
        reasons.append(f"final phase {final_phase} != {expect_final}")
    if expected is not None and ravi_final != expected:
        reasons.append(f"ravi final hearing {sorted(ravi_final)} != {sorted(expected)}")
    verdict = "uncertain" if not has_probe else ("fail" if reasons else "pass")
    return {
        "call_id": call_id,
        "verdict": verdict,
        "reasons": reasons,
        "phases": [(round(t), p.value) for t, p in tl],
        "final_phase": final_phase.value if final_phase else None,
        "ravi_final_hearing": sorted(ravi_final),
        "leaks": [vars(iv) | {"dur_ms": iv.dur_ms} for iv in leaks],
        "hold_entry_tail_ms": [iv.dur_ms for iv in tails],
        "max_dead_air_ms": max((g.dur_ms for g in gaps), default=0.0),
        "transition_gaps": transition_gaps(trace, call_id),
        "reconcile_latency_ms": [r["latency_ms"] for r in trace.of("reconcile", call_id=call_id)],
        "apply_call_ms": [r["dur_ms"] for r in trace.of("apply", call_id=call_id)],
        "stream_anomalies": [r for r in trace.of("stream_stats", call_id=call_id)
                             if r["expected_frames"] >= 25 and r["frames"] > 1.5 * r["expected_frames"]],
    }
