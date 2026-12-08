"""Track names and fresh sid resolution.

Routing is keyed by (role, track name). Track sids change on every republish or full
reconnect (see "Findings: reset leak and LiveKit API" in the plan), and UpdateSubscriptions accepts an unknown sid silently,
so sids are resolved fresh from ListParticipants right before every apply.
"""

from __future__ import annotations

from dataclasses import dataclass

from livekit import api

ROLES = ("ravi", "aria", "priya")
TRACKS = {"ravi": ("ravi-voice",), "aria": ("aria-voice", "hold-music"), "priya": ("priya-voice",)}
TONE_HZ = {"ravi-voice": 300.0, "hold-music": 440.0, "priya-voice": 700.0, "aria-voice": 1000.0}


@dataclass(frozen=True)
class Identities:
    """Maps roles to participant identities. prefix is used in multi-call tests, e.g. 'c123-'."""

    prefix: str = ""

    def of(self, role: str) -> str:
        return f"{self.prefix}{role}"

    def role(self, identity: str) -> str | None:
        if identity.startswith(self.prefix):
            r = identity[len(self.prefix):]
            if r in ROLES:
                return r
        return None


@dataclass
class RoomSnapshot:
    present: set[str]                      # roles present in the room
    sids: dict[str, str]                   # track name -> sid (only our known tracks)
    other_sids: dict[str, list[str]]       # identity -> sids of unknown tracks (still unsubscribed for privacy)


async def snapshot(lk: api.LiveKitAPI, room: str, ids: Identities) -> RoomSnapshot:
    res = await lk.room.list_participants(api.ListParticipantsRequest(room=room))
    present: set[str] = set()
    sids: dict[str, str] = {}
    other: dict[str, list[str]] = {}
    for p in res.participants:
        role = ids.role(p.identity)
        if role:
            present.add(role)
        for t in p.tracks:
            if role and t.name in TRACKS[role]:
                sids[t.name] = t.sid
            else:
                other.setdefault(p.identity, []).append(t.sid)
    return RoomSnapshot(present, sids, other)
