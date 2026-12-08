"""Pure tests: transition table, routing invariants, apply ordering. No LiveKit, no DB."""

from wt.apply import plan
from wt.phases import LIVE, PRIVATE, ROUTING, TRANSITIONS, Action, Event, Phase, next_step, routing_for
from wt.tracks import Identities, RoomSnapshot

IDS = Identities()
ALL_SIDS = {"ravi-voice": "TR_r", "aria-voice": "TR_a", "hold-music": "TR_m", "priya-voice": "TR_p"}


def test_happy_path_sequence():
    p = Phase.TALKING
    for ev, want in [
        (Event.TRANSFER_REQUESTED, Phase.HOLD),
        (Event.DIAL_STARTED, Phase.DIALING),
        (Event.HUMAN_ANSWERED, Phase.BRIEFING),
        (Event.BRIEFING_DONE, Phase.CONNECTED),
    ]:
        p = next_step(p, ev).to
        assert p == want


def test_every_failure_resolves_to_talking():
    cancels = [
        (Phase.DIALING, Event.RING_TIMEOUT), (Phase.DIALING, Event.HUMAN_DECLINED),
        (Phase.DIALING, Event.HUMAN_VOICEMAIL), (Phase.BRIEFING, Event.BRIEFING_DEADLINE),
        (Phase.BRIEFING, Event.HUMAN_LEFT), (Phase.BRIEFING, Event.HUMAN_DECLINED),
        (Phase.BRIEFING, Event.HUMAN_VOICEMAIL), (Phase.CONNECTED, Event.HUMAN_LEFT),
        (Phase.CONNECTED, Event.CONNECT_FAILED),
    ]
    for ph, ev in cancels:
        step = next_step(ph, ev)
        assert step.to == Phase.TALKING, (ph, ev)
        assert Action.REMOVE_HUMAN in step.actions


def test_caller_left_ends_every_live_phase():
    for ph in LIVE:
        assert next_step(ph, Event.CALLER_LEFT).to == Phase.DONE


def test_done_is_terminal_and_unknown_events_are_ignored():
    for ev in Event:
        assert next_step(Phase.DONE, ev) is None
    assert next_step(Phase.TALKING, Event.BRIEFING_DONE) is None
    assert next_step(Phase.CONNECTED, Event.RING_TIMEOUT) is None


def test_reconcile_only_events_never_change_phase():
    for ev in (Event.PARTICIPANT_CONNECTED, Event.TRACK_PUBLISHED, Event.RECONNECTED, Event.PERIODIC):
        assert not any(k[1] == ev for k in TRANSITIONS)


def test_routing_privacy_and_no_dead_air_by_design():
    for ph in LIVE:
        r = routing_for(ph)
        assert r["ravi"], f"ravi hears nothing in {ph}"
        if ph in PRIVATE:
            assert not (r["ravi"] & {"aria-voice", "priya-voice"}), ph
    assert set(ROUTING) == set(LIVE)


def _snap(present=("ravi", "aria", "priya"), sids=None):
    return RoomSnapshot(set(present), dict(sids or ALL_SIDS), {})


def test_plan_hold_unsubscribes_voice_before_music():
    s1, s2, s3 = plan(routing_for(Phase.HOLD), _snap(), IDS)
    assert "TR_a" in s1["ravi"][0] and s1["ravi"][1] is False
    assert s2["ravi"] == (["TR_m"], True)
    assert "ravi" not in s3


def test_plan_connect_adds_priya_before_removing_music():
    s1, s2, s3 = plan(routing_for(Phase.CONNECTED), _snap(), IDS)
    assert "TR_m" not in s1.get("ravi", ([], False))[0]
    assert s2["ravi"] == (["TR_p"], True)
    assert s3["ravi"] == (["TR_m"], False)


def test_plan_skips_absent_listeners_and_tracks():
    s1, s2, s3 = plan(routing_for(Phase.TALKING), _snap(present=("ravi", "aria"),
                                                        sids={k: v for k, v in ALL_SIDS.items() if k != "priya-voice"}), IDS)
    assert "priya" not in s1 and "priya" not in s2
    assert s2["ravi"] == (["TR_a"], True)
    assert s3["ravi"] == (["TR_m"], False)
    assert s2["aria"] == (["TR_r"], True)


def test_plan_never_subscribes_to_own_tracks():
    for ph in LIVE:
        for stage in plan(routing_for(ph), _snap(), IDS):
            sids, sub = stage.get("aria", ([], False))
            assert "TR_a" not in sids and "TR_m" not in sids


def test_plan_unsubscribes_unknown_tracks_for_privacy():
    snap = RoomSnapshot({"ravi", "aria"}, dict(ALL_SIDS), {"stranger": ["TR_x"]})
    s1, _, _ = plan(routing_for(Phase.BRIEFING), snap, IDS)
    assert "TR_x" in s1["ravi"][0]
