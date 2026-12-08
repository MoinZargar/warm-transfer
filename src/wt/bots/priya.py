"""Human (nurse) bot with a scripted behaviour. Started by BotDialer; stands in for a phone call.

Publishes priya-voice with default permissions (anyone may subscribe), like a phone-dialed human.
Not built: restricting it to Aria until connect (set_track_subscription_permissions) would remove the
human-join gap; see the plan, "Possible fix for the human-join gap"."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum

from ..trace import Trace
from ..tracks import Identities
from .base import ToneBot


class Behaviour(StrEnum):
    ANSWER = "answer"                                   # join, wait, send put_through
    NO_ANSWER = "no_answer"                             # never join -> ring_timeout
    DECLINE = "decline"                                 # join, send decline
    VOICEMAIL = "voicemail"                             # join, send voicemail
    SILENT = "silent"                                   # join, publish silence, never put_through
    HANGUP_DURING_BRIEFING = "hangup_during_briefing"   # leave hangup_ms after joining
    HANGUP_AFTER_CONNECT = "hangup_after_connect"       # put_through, then leave hangup_ms later


@dataclass(frozen=True)
class PriyaScript:
    behaviour: Behaviour = Behaviour.ANSWER
    ring_delay_ms: int = 500
    briefing_ms: int = 2000
    hangup_ms: int = 1500


class PriyaBot(ToneBot):
    def __init__(self, room_name: str, ids: Identities, trace: Trace, call_id: str, script: PriyaScript):
        super().__init__("priya", "priya-voice", room_name, ids, trace, call_id, auto_subscribe=True,
                         silent=script.behaviour == Behaviour.SILENT)
        self.script = script

    async def run(self):
        s = self.script
        await asyncio.sleep(s.ring_delay_ms / 1000)
        if s.behaviour == Behaviour.NO_ANSWER:
            self.trace.emit("bot", call_id=self.call_id, who="priya", ev="no_answer")
            return
        await self.join()
        if s.behaviour == Behaviour.DECLINE:
            await self.send_control("decline")
        elif s.behaviour == Behaviour.VOICEMAIL:
            await self.send_control("voicemail")
        elif s.behaviour == Behaviour.SILENT:
            pass
        elif s.behaviour == Behaviour.HANGUP_DURING_BRIEFING:
            await asyncio.sleep(s.hangup_ms / 1000)
            await self.leave("hung_up")
        else:
            await asyncio.sleep(s.briefing_ms / 1000)
            await self.send_control("put_through")
            if s.behaviour == Behaviour.HANGUP_AFTER_CONNECT:
                await asyncio.sleep(s.hangup_ms / 1000)
                await self.leave("hung_up")
