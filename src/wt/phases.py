"""Phases, events, the transition table and routing_for(phase). Pure: no I/O.

Implements the one-room design from Synthio Labs' post "Anatomy of a Warm Transfer"
(Shashank Tyagi): every phase is just a different set of subscriptions in one room.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Phase(StrEnum):
    TALKING = "TALKING"
    HOLD = "HOLD"
    DIALING = "DIALING"
    BRIEFING = "BRIEFING"
    CONNECTED = "CONNECTED"
    DONE = "DONE"


LIVE = frozenset({Phase.TALKING, Phase.HOLD, Phase.DIALING, Phase.BRIEFING, Phase.CONNECTED})
PRIVATE = frozenset({Phase.HOLD, Phase.DIALING, Phase.BRIEFING})  # caller must not hear aria/priya


class Event(StrEnum):
    TRANSFER_REQUESTED = "transfer_requested"
    DIAL_STARTED = "dial_started"
    HUMAN_ANSWERED = "human_answered"
    HUMAN_DECLINED = "human_declined"
    HUMAN_VOICEMAIL = "human_voicemail"
    RING_TIMEOUT = "ring_timeout"
    BRIEFING_DONE = "briefing_done"
    BRIEFING_DEADLINE = "briefing_deadline"
    HUMAN_LEFT = "human_left"
    CONNECT_FAILED = "connect_failed"
    CALLER_LEFT = "caller_left"
    # reconcile-only events: no phase change
    PARTICIPANT_CONNECTED = "participant_connected"
    TRACK_PUBLISHED = "track_published"
    RECONNECTED = "reconnected"
    PERIODIC = "periodic"


RECONCILE_ONLY = frozenset(
    {Event.PARTICIPANT_CONNECTED, Event.TRACK_PUBLISHED, Event.RECONNECTED, Event.PERIODIC}
)

TIMER_EVENTS = frozenset({Event.RING_TIMEOUT, Event.BRIEFING_DEADLINE})


class Action(StrEnum):
    """Side effects the controller performs after a successful transition."""

    DIAL = "dial"                         # dialer.dial(); then start ring timer
    START_RING_TIMER = "start_ring_timer"
    CANCEL_RING_TIMER = "cancel_ring_timer"
    START_BRIEFING_DEADLINE = "start_briefing_deadline"
    CANCEL_BRIEFING_DEADLINE = "cancel_briefing_deadline"
    REMOVE_HUMAN = "remove_human"
    PARK_AGENT = "park_agent"             # suppress parked Aria's idle prompts / inactivity timeout
    UNPARK_AGENT = "unpark_agent"
    END_CALL = "end_call"                 # release human, cancel timers, close the call
    CONTINUE_DIALING = "continue_dialing"  # HOLD -> DIALING right after hold is applied


@dataclass(frozen=True)
class Step:
    to: Phase
    actions: tuple[Action, ...] = ()


_CANCEL_FROM_DIALING = Step(Phase.TALKING, (Action.CANCEL_RING_TIMER, Action.REMOVE_HUMAN))
_CANCEL_FROM_BRIEFING = Step(Phase.TALKING, (Action.CANCEL_BRIEFING_DEADLINE, Action.REMOVE_HUMAN))
_HANDBACK = Step(Phase.TALKING, (Action.UNPARK_AGENT, Action.REMOVE_HUMAN))
_END = Step(Phase.DONE, (Action.END_CALL,))

TRANSITIONS: dict[tuple[Phase, Event], Step] = {
    (Phase.TALKING, Event.TRANSFER_REQUESTED): Step(Phase.HOLD, (Action.CONTINUE_DIALING,)),
    (Phase.HOLD, Event.DIAL_STARTED): Step(Phase.DIALING, (Action.DIAL, Action.START_RING_TIMER)),
    (Phase.DIALING, Event.HUMAN_ANSWERED): Step(
        Phase.BRIEFING, (Action.CANCEL_RING_TIMER, Action.START_BRIEFING_DEADLINE)
    ),
    (Phase.DIALING, Event.RING_TIMEOUT): _CANCEL_FROM_DIALING,
    (Phase.DIALING, Event.HUMAN_DECLINED): _CANCEL_FROM_DIALING,
    (Phase.DIALING, Event.HUMAN_VOICEMAIL): _CANCEL_FROM_DIALING,
    # A bot "answers" by joining, so decline / voicemail can also arrive in BRIEFING
    # (with SIP, voicemail detection also happens after the line is answered).
    (Phase.BRIEFING, Event.HUMAN_DECLINED): _CANCEL_FROM_BRIEFING,
    (Phase.BRIEFING, Event.HUMAN_VOICEMAIL): _CANCEL_FROM_BRIEFING,
    (Phase.BRIEFING, Event.BRIEFING_DONE): Step(
        Phase.CONNECTED, (Action.CANCEL_BRIEFING_DEADLINE, Action.PARK_AGENT)
    ),
    (Phase.BRIEFING, Event.BRIEFING_DEADLINE): _CANCEL_FROM_BRIEFING,
    (Phase.BRIEFING, Event.HUMAN_LEFT): _CANCEL_FROM_BRIEFING,
    (Phase.CONNECTED, Event.HUMAN_LEFT): _HANDBACK,
    (Phase.CONNECTED, Event.CONNECT_FAILED): _HANDBACK,
}
for _p in LIVE:
    TRANSITIONS[(_p, Event.CALLER_LEFT)] = _END


def next_step(phase: Phase, event: Event) -> Step | None:
    """The step for (phase, event), or None if the event is ignored in this phase."""
    return TRANSITIONS.get((Phase(phase), Event(event)))


# Who hears which track, per phase. Keyed by role and track name, never by track sid.
ROUTING: dict[Phase, dict[str, frozenset[str]]] = {
    Phase.TALKING: {"ravi": frozenset({"aria-voice"}), "aria": frozenset({"ravi-voice"}), "priya": frozenset()},
    Phase.HOLD: {"ravi": frozenset({"hold-music"}), "aria": frozenset(), "priya": frozenset()},
    Phase.DIALING: {"ravi": frozenset({"hold-music"}), "aria": frozenset(), "priya": frozenset()},
    Phase.BRIEFING: {"ravi": frozenset({"hold-music"}), "aria": frozenset({"priya-voice"}), "priya": frozenset({"aria-voice"})},
    Phase.CONNECTED: {"ravi": frozenset({"priya-voice"}), "aria": frozenset(), "priya": frozenset({"ravi-voice"})},
}

HOLD_MUSIC = "hold-music"
TRACK_OWNER = {"ravi-voice": "ravi", "aria-voice": "aria", "hold-music": "aria", "priya-voice": "priya"}


def routing_for(phase: Phase) -> dict[str, frozenset[str]]:
    if Phase(phase) == Phase.DONE:
        raise ValueError("DONE has no routing")
    return ROUTING[Phase(phase)]
