"""Aria: the AI-agent participant. Publishes aria-voice and hold-music at join and hosts the controller.

Test mode: tones (1000 Hz voice, 440 Hz music). transfer_requested is injected by the test
harness by calling controller.handle() directly, standing in for the LLM tool call that runs
inside Aria's own process in demo mode. The human signals over data topic wt.control.
"""

from __future__ import annotations

import json

from livekit import api, rtc

from ..bots.base import CONTROL_TOPIC, token
from ..bots.probe import Probe
from ..bots.tone import Tone
from ..config import Settings, settings as default_settings
from ..controller import CallController, FailHook
from ..db import Db
from ..dialer import HumanDialer
from ..phases import Event
from ..trace import Trace
from ..tracks import TONE_HZ, Identities

CONTROL_EVENTS = {"put_through": Event.BRIEFING_DONE, "decline": Event.HUMAN_DECLINED,
                  "voicemail": Event.HUMAN_VOICEMAIL}


class Aria:
    def __init__(self, *, call_id: str, room_name: str, ids: Identities, db: Db, lk: api.LiveKitAPI,
                 trace: Trace, dialer: HumanDialer, cfg: Settings = default_settings,
                 lock_enabled: bool | None = None, fail_hook: FailHook | None = None):
        self.call_id, self.room_name, self.ids, self.db, self.trace = call_id, room_name, ids, db, trace
        self.identity = ids.of("aria")
        self.controller = CallController(db=db, lk=lk, call_id=call_id, room=room_name, ids=ids, trace=trace,
                                         dialer=dialer, cfg=cfg, lock_enabled=lock_enabled, fail_hook=fail_hook)
        self.room: rtc.Room | None = None
        self.probe = Probe("aria", trace, call_id)
        self.tones: list[Tone] = []

    async def start(self, *, create_call: bool = True):
        if create_call:
            await self.db.create_call(self.call_id, self.room_name)
            self.trace.emit("call_created", call_id=self.call_id, phase="TALKING", version=1)
        self.room = rtc.Room()
        self.controller.view = self.view
        self._wire(self.room)
        self.probe.attach(self.room)
        await self.room.connect(default_settings.livekit_url, token(self.identity, self.room_name),
                                rtc.RoomOptions(auto_subscribe=False))
        for name in ("aria-voice", "hold-music"):
            t = Tone(self.room, name, TONE_HZ[name])
            await t.start()
            self.tones.append(t)
        self.trace.emit("bot", call_id=self.call_id, who="aria", ev="joined")
        self.controller.start_periodic()
        await self.controller.handle(Event.PARTICIPANT_CONNECTED)

    def _wire(self, room: rtc.Room):
        c = self.controller
        priya, ravi = self.ids.of("priya"), self.ids.of("ravi")

        def ev(e: Event, **kw):
            self.trace.emit("lk_event", call_id=self.call_id, event=e.value, **kw)
            c.spawn(c.handle(e))

        def fast(**kw):
            c.spawn(c.privacy_fast_path(**kw))

        @room.on("participant_connected")
        def _pc(p: rtc.RemoteParticipant):
            role = self.ids.role(p.identity)
            if role:
                fast(listener=role, trigger=Event.PARTICIPANT_CONNECTED)
            if p.identity == priya:
                ev(Event.HUMAN_ANSWERED, identity=p.identity)
            ev(Event.PARTICIPANT_CONNECTED, identity=p.identity)

        @room.on("participant_disconnected")
        def _pd(p: rtc.RemoteParticipant):
            self.trace.emit("lk_event", call_id=self.call_id, event="participant_disconnected", identity=p.identity)
            if p.identity == priya:
                c.human_disconnected()
            elif p.identity == ravi:
                c.caller_disconnected()

        @room.on("track_published")
        def _tp(pub, p):
            # A (re)published track means a fresh sid with default subscriptions for everyone, and,
            # if the publisher's session was rebuilt, its own subscriptions were reset too.
            fast(track=(pub.name, pub.sid), listener=self.ids.role(p.identity))
            ev(Event.TRACK_PUBLISHED, identity=p.identity, track=pub.name, sid=pub.sid)

        @room.on("local_track_published")
        def _ltp(pub, track):
            fast(track=(pub.name, pub.sid))
            ev(Event.TRACK_PUBLISHED, identity=self.identity, track=pub.name, sid=pub.sid)

        @room.on("local_track_subscribed")
        def _lts(track):
            # Someone just subscribed to one of Aria's tracks (e.g. a default subscription after
            # a republish). Re-block it at once if the current phase forbids it.
            pub = next((p for p in room.local_participant.track_publications.values() if p.track is track), None)
            name, sid = (pub.name, pub.sid) if pub else (track.name, track.sid)
            self.trace.emit("lk_event", call_id=self.call_id, event="local_track_subscribed", track=name, sid=sid)
            fast(track=(name, sid))

        @room.on("local_track_republished")
        def _ltr(pub, previous_sid):
            fast(track=(pub.name, pub.sid))
            ev(Event.TRACK_PUBLISHED, identity=self.identity, track=pub.name, sid=pub.sid,
               previous_sid=previous_sid, note="republished")

        @room.on("reconnected")
        def _rc():
            ev(Event.RECONNECTED)

        @room.on("data_received")
        def _dr(pkt: rtc.DataPacket):
            if pkt.topic != CONTROL_TOPIC or pkt.participant is None:
                return
            if pkt.participant.identity != priya:
                return
            try:
                msg = json.loads(pkt.data.decode())
            except ValueError:
                return
            e = CONTROL_EVENTS.get(msg.get("type"))
            if e:
                ev(e, identity=pkt.participant.identity, msg=msg.get("type"))
                c.spawn(room.local_participant.publish_data(
                    json.dumps({"type": "ack", "of": msg.get("type")}), reliable=True, topic=CONTROL_TOPIC,
                    destination_identities=[priya]))

    def view(self) -> tuple[set[str], dict[str, str]]:
        """Roles present and track name -> sid, from this participant's own room state."""
        present, sids = {"aria"}, {}
        if self.room is None:
            return present, sids
        for pub in self.room.local_participant.track_publications.values():
            sids[pub.name] = pub.sid
        for p in self.room.remote_participants.values():
            role = self.ids.role(p.identity)
            if role:
                present.add(role)
                for pub in p.track_publications.values():
                    sids[pub.name] = pub.sid
        return present, sids

    async def stop(self):
        await self.controller.stop()
        await self.probe.close()
        for t in self.tones:
            await t.stop()
        if self.room:
            await self.room.disconnect()
