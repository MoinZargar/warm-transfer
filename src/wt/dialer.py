"""Reaching the human. Version 1 uses BotDialer (a Priya bot joins the room); no SIP."""

from __future__ import annotations

import asyncio
from typing import Protocol

from livekit import api

from .bots.priya import PriyaBot, PriyaScript
from .trace import Trace
from .tracks import Identities


class HumanDialer(Protocol):
    async def dial(self, call_id: str, room: str) -> None: ...
    async def hangup(self, call_id: str, room: str) -> None: ...


class BotDialer:
    """Starts a Priya bot with a scripted behaviour, after its ring delay."""

    def __init__(self, lk: api.LiveKitAPI, ids: Identities, trace: Trace, script: PriyaScript):
        self.lk, self.ids, self.trace, self.script = lk, ids, trace, script
        self.bot: PriyaBot | None = None
        self._task: asyncio.Task | None = None

    async def dial(self, call_id: str, room: str) -> None:
        self.trace.emit("dial", call_id=call_id, behaviour=self.script.behaviour.value)
        self.bot = PriyaBot(room, self.ids, self.trace, call_id, self.script)
        self._task = asyncio.create_task(self.bot.run())

    async def hangup(self, call_id: str, room: str) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        identity = self.ids.of("priya")
        try:
            await self.lk.room.remove_participant(api.RoomParticipantIdentity(room=room, identity=identity))
            removed = True
        except api.ServerError:
            removed = False  # already gone
        self.trace.emit("hangup", call_id=call_id, identity=identity, removed=removed)
        if self.bot:
            await self.bot.close()

    async def close(self):
        if self._task and not self._task.done():
            self._task.cancel()
        if self.bot:
            await self.bot.close()
