"""Invariants and metrics, computed only from the trace.

Privacy: while the phase is HOLD, DIALING or BRIEFING, Ravi's probe must never contain
aria-voice (1000 Hz) or priya-voice (700 Hz). One exception is classified separately rather than
hidden: the short tail of Aria's voice right after TALKING -> HOLD (in the real system that is Aria
saying "please hold", not the briefing; with tones, Aria's tone never stops). It is reported as
hold_entry_tail_ms and must stay under HOLD_ENTRY_BUDGET_MS.

Second classified exception: human_join_tail. When the human joins and publishes, LiveKit gives the
caller a DEFAULT subscription to the new track before any unsubscribe can name it, so the caller may
hear the start of the human's greeting (not the briefing: aria-voice is already blocked). This is
recorded per run and must stay under HUMAN_JOIN_BUDGET_MS. The 150 ms budget was set AFTER seeing
69 and 83 ms in the first failure-case runs. Any other exposure is a leak.
Possible fix, NOT built (Moin's call): a publisher-side allow-list on the human's client
(set_track_subscription_permissions: only Aria until connect) would make this 0 ms by enforcement;
it needs a cooperating human client, so it can't cover a phone-dialed human. See the plan,
"Possible fix for the human-join gap".

Third classified exception: reset_tail. After an injected reset (case 8), the caller may hear
forbidden tracks until the fast path / reconcile catches up. Recorded per run; must stay under
RESET_BUDGET_MS (300 ms, set before the first reset run). A run whose probe has a gap over
PROBE_GAP_MS (e.g. laptop standby) is graded uncertain, never pass.

Dead air: while the call is live, Ravi's probe must never be empty for longer than DEAD_AIR_MS.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .bots.probe import WINDOW_MS
from .phases import PRIVATE, Phase, routing_for
from .trace import Trace

DEAD_AIR_MS = 500.0
HOLD_ENTRY_BUDGET_MS = 300.0
HUMAN_JOIN_BUDGET_MS = 150.0
PROBE_GAP_MS = 1000.0          # probe samples every 20 ms; a longer gap means the run was paused (e.g. laptop standby)
RESET_BUDGET_MS = 300.0        # set BEFORE the first reset runs; exposure right after an injected reset
RESET_WINDOW_MS = 5000.0       # exposure starting this soon after a reset marker counts as the reset tail
HUMAN_JOIN_WINDOW_MS = 500.0   # an exposure starting this soon after priya-voice is published counts as the join tail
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
    resets = [r["t_ms"] for r in trace.of("reset", call_id=call_id)]
    human_tracks = [r["t_ms"] for r in trace.of("lk_event", call_id=call_id, event="track_published")
                    if r.get("track") == "priya-voice"]
    samples = []
    for t, hears in probes(trace, call_id, "ravi"):
        ph = phase_at(tl, t)
        bad_tracks = sorted(hears & PRIVATE_TRACKS)
        samples.append((t, bool(ph in PRIVATE and bad_tracks), ph, bad_tracks))
    out = _runs(samples)
    for iv in out:
        tail = any(0 <= iv.start - h <= HOLD_ENTRY_BUDGET_MS for h in hold_entries) and iv.tracks == ["aria-voice"]
        join = any(0 <= iv.start - h <= HUMAN_JOIN_WINDOW_MS for h in human_tracks) and iv.tracks == ["priya-voice"]
        after_reset = any(0 <= iv.start - r <= RESET_WINDOW_MS for r in resets)
        iv.kind = ("hold_entry_tail" if tail else "human_join_tail" if join
                   else "reset_tail" if after_reset else "leak")
    return out


BOT_GONE = {"left", "caller_hung_up", "left_for_rejoin", "hung_up", "closed"}


def connected(trace: Trace, call_id: str, who: str) -> list[tuple[float, float]]:
    """Intervals while a bot was in the room (from its own joined/left records)."""
    out, start = [], None
    for r in trace.of("bot", call_id=call_id, who=who):
        if r["ev"] == "joined" and start is None:
            start = r["t_ms"]
        elif r["ev"] in BOT_GONE and start is not None:
            out.append((start, r["t_ms"]))
            start = None
    if start is not None:
        out.append((start, float("inf")))
    return out


def dead_air(trace: Trace, call_id: str) -> list[Interval]:
    """Empty-probe runs for Ravi while the call is live and Ravi is in the room,
    from the first time he heard anything. Silence while Ravi himself is disconnected
    is not dead air (he isn't there to hear it)."""
    tl = timeline(trace, call_id)
    ps = probes(trace, call_id, "ravi")
    first = next((t for t, h in ps if h), None)
    if first is None:
        return []
    present = connected(trace, call_id, "ravi")
    samples = []
    for t, hears in ps:
        if t < first:
            continue
        ph = phase_at(tl, t)
        if not any(a <= t < b for a, b in present):
            samples.append((t, False, ph, []))  # Ravi away: ends any run, never counted
            continue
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
    joins = [iv for iv in priv if iv.kind == "human_join_tail"]
    reset_tails = [iv for iv in priv if iv.kind == "reset_tail"]
    gaps = dead_air(trace, call_id)
    tl = timeline(trace, call_id)
    final_phase = tl[-1][1] if tl else None
    ravi_final = final_hearing(trace, call_id, "ravi")
    expected = set(routing_for(final_phase)["ravi"]) if final_phase and final_phase != Phase.DONE else None
    has_probe = bool(probes(trace, call_id, "ravi"))
    pts = [t for t, _ in probes(trace, call_id, "ravi")]
    probe_gap = max((b - a for a, b in zip(pts, pts[1:])), default=0.0)
    reasons = []
    if not has_probe:
        reasons.append("no probe data")
    if leaks:
        reasons.append(f"{len(leaks)} privacy leak(s)")
    if any(iv.dur_ms > HOLD_ENTRY_BUDGET_MS for iv in tails):
        reasons.append("hold-entry tail over budget")
    if any(iv.dur_ms > HUMAN_JOIN_BUDGET_MS for iv in joins):
        reasons.append(f"human-join tail over {HUMAN_JOIN_BUDGET_MS} ms")
    if any(iv.dur_ms > RESET_BUDGET_MS for iv in reset_tails):
        reasons.append(f"reset exposure over {RESET_BUDGET_MS} ms")
    if any(g.dur_ms > DEAD_AIR_MS for g in gaps):
        reasons.append(f"dead air over {DEAD_AIR_MS} ms")
    if expect_final is not None and final_phase != expect_final:
        reasons.append(f"final phase {final_phase} != {expect_final}")
    if expected is not None and ravi_final != expected:
        reasons.append(f"ravi final hearing {sorted(ravi_final)} != {sorted(expected)}")
    if probe_gap > PROBE_GAP_MS:
        reasons.append(f"probe gap {probe_gap:.0f} ms (process or machine paused?)")
    verdict = "uncertain" if (not has_probe or probe_gap > PROBE_GAP_MS) else ("fail" if reasons else "pass")
    return {
        "call_id": call_id,
        "verdict": verdict,
        "reasons": reasons,
        "phases": [(round(t), p.value) for t, p in tl],
        "final_phase": final_phase.value if final_phase else None,
        "ravi_final_hearing": sorted(ravi_final),
        "leaks": [vars(iv) | {"dur_ms": iv.dur_ms} for iv in leaks],
        "hold_entry_tail_ms": [iv.dur_ms for iv in tails],
        "human_join_tail_ms": [iv.dur_ms for iv in joins],
        "reset_tails": [vars(iv) | {"dur_ms": iv.dur_ms} for iv in reset_tails],
        "max_dead_air_ms": max((g.dur_ms for g in gaps), default=0.0),
        "transition_gaps": transition_gaps(trace, call_id),
        "reconcile_latency_ms": [r["latency_ms"] for r in trace.of("reconcile", call_id=call_id)],
        "apply_call_ms": [r["dur_ms"] for r in trace.of("apply", call_id=call_id)],
        "stream_anomalies": [r for r in trace.of("stream_stats", call_id=call_id)
                             if r["expected_frames"] >= 25 and r["frames"] > 1.5 * r["expected_frames"]],
    }


# ---------------------------------------------------------------- invariant 4: DB and hearing agree

AGREE_AFTER_MS = 1000.0
AGREE_WINDOW_MS = 200.0
_NOISY = {"transition", "reset", "reset_done", "bot", "hangup", "dial"}
_OWNER = {"ravi-voice": "ravi", "aria-voice": "aria", "hold-music": "aria", "priya-voice": "priya"}


def hearing(trace: Trace, call_id: str, listener: str, start: float, end: float) -> set[str]:
    """Union of tones the listener's probe detected in [start, end]. Audio is the only ground truth:
    the client SDK does not report server-driven unsubscribes (the track stays 'subscribed' on the
    client while the audio stops), and the server API cannot report subscriptions."""
    out: set[str] = set()
    for t, h in probes(trace, call_id, listener):
        if start <= t <= end:
            out |= h
    return out


def agreement(trace: Trace, call_id: str, roles: tuple[str, ...] = ("ravi", "aria", "priya")) -> list[dict]:
    """Invariant 4. AGREE_AFTER_MS after each reconcile, if nothing else happened in between, every
    connected listener must hear exactly routing_for(phase), restricted to audible tracks whose owner
    is connected. Own track excluded (an SDK glitch occasionally echoes it). Returns mismatches:
    stale or mixed routing that stayed in place."""
    tl = timeline(trace, call_id)
    noisy = sorted(r["t_ms"] for r in trace.records if r.get("call_id") == call_id and (
        r["kind"] in _NOISY or (r["kind"] == "lk_event" and str(r.get("event", "")).startswith("participant"))))
    present = {role: connected(trace, call_id, role) for role in roles}
    silent = {r["who"] for r in trace.of("bot", call_id=call_id) if r["ev"] == "joined" and r.get("silent")}
    last_probe = {role: max((t for t, _ in probes(trace, call_id, role)), default=-1.0) for role in roles}
    out, seen = [], set()
    for rec in trace.of("reconcile", call_id=call_id):
        t = rec["t_ms"] + AGREE_AFTER_MS
        if any(rec["t_ms"] < n <= t + AGREE_WINDOW_MS for n in noisy):
            continue
        if any(last_probe[r] < t + AGREE_WINDOW_MS for r in roles if last_probe[r] >= 0):
            continue  # check point lies past the recorded data
        ph = phase_at(tl, t)
        if ph is None or ph == Phase.DONE or round(t) in seen or phase_at(tl, t + AGREE_WINDOW_MS) != ph:
            continue
        seen.add(round(t))
        routing = routing_for(ph)
        up = {r for r, iv in present.items() if any(a <= t and t + AGREE_WINDOW_MS < b for a, b in iv)}
        for role in roles:
            if role not in up:
                continue
            audible = {n for n, o in _OWNER.items() if o in up and o != role and o not in silent}
            want = set(routing[role]) & audible
            have = hearing(trace, call_id, role, t, t + AGREE_WINDOW_MS) & audible
            if have != want:
                out.append({"t_ms": round(t, 1), "phase": ph.value, "listener": role,
                            "want": sorted(want), "have": sorted(have)})
    return out
