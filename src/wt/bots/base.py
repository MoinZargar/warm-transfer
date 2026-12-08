"""A tone-playing participant with an FFT probe. Ravi and Priya are built on this."""

from __future__ import annotations

import asyncio
import json

from livekit import api, rtc

from ..config import settings
from ..trace import Trace
from ..tracks import TONE_HZ, Identities
from .probe import Probe
from .tone import Tone

CONTROL_TOPIC = "wt.control"


def token(identity: str, room: str) -> str:
    return (
        api.AccessToken(settings.api_key, settings.api_secret)
        .with_identity(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .to_jwt()
    )


class ToneBot:
    def __init__(self, role: str, track_name: str, room_name: str, ids: Identities, trace: Trace,
                 call_id: str, *, auto_subscribe: bool = True, silent: bool = False):
        self.role, self.track_name, self.room_name = role, track_name, room_name
        self.ids, self.trace, self.call_id = ids, trace, call_id
        self.auto_subscribe, self.silent = auto_subscribe, silent
        self.identity = ids.of(role)
        self.room: rtc.Room | None = None
        self.tone: Tone | None = None
        self.probe = Probe(role, trace, call_id)

    async def join(self):
        self.room = rtc.Room()
        self.probe.attach(self.room)
        await self.room.connect(settings.livekit_url, token(self.identity, self.room_name),
                                rtc.RoomOptions(auto_subscribe=self.auto_subscribe))
        self.tone = Tone(self.room, self.track_name, None if self.silent else TONE_HZ[self.track_name])
        sid = await self.tone.start()
        self.trace.emit("bot", call_id=self.call_id, who=self.role, ev="joined", track_sid=sid,
                        silent=self.silent)

    async def leave(self, ev: str = "left"):
        if self.tone:
            await self.tone.stop()
        if self.room:
            await self.room.disconnect()
        self.trace.emit("bot", call_id=self.call_id, who=self.role, ev=ev)

    async def rejoin(self):
        """Full rejoin with the same identity (case 8a): disconnect, then connect fresh."""
        await self.leave("left_for_rejoin")
        await self.join()

    ACK_WAIT_S = 0.3
    MAX_SENDS = 10

    async def send_control(self, msg_type: str):
        """Send a control message to Aria and re-send until she acks it. A message that arrives
        before Aria's SDK knows this participant has no known sender and is dropped, so
        fire-and-forget is not enough (seen in the decline test)."""
        acked = asyncio.Event()

        def on_data(pkt: rtc.DataPacket):
            if pkt.topic != CONTROL_TOPIC:
                return
            try:
                msg = json.loads(pkt.data.decode())
            except ValueError:
                return
            if msg.get("type") == "ack" and msg.get("of") == msg_type:
                acked.set()

        self.room.on("data_received", on_data)
        try:
            for n in range(1, self.MAX_SENDS + 1):
                await self.room.local_participant.publish_data(
                    json.dumps({"type": msg_type}), reliable=True, topic=CONTROL_TOPIC,
                    destination_identities=[self.ids.of("aria")],
                )
                self.trace.emit("bot", call_id=self.call_id, who=self.role, ev="sent", msg=msg_type, attempt=n)
                try:
                    await asyncio.wait_for(acked.wait(), self.ACK_WAIT_S)
                    self.trace.emit("bot", call_id=self.call_id, who=self.role, ev="acked", msg=msg_type, attempt=n)
                    return
                except asyncio.TimeoutError:
                    continue
            self.trace.emit("bot", call_id=self.call_id, who=self.role, ev="not_acked", msg=msg_type)
        finally:
            self.room.off("data_received", on_data)

    async def close(self):
        await self.probe.close()
        try:
            await self.leave("closed")
        except Exception:
            pass
