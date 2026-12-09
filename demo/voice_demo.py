"""Real-voice demo for the video. Not used by the tests.

Aria becomes a voice agent (livekit-agents: STT -> LLM -> TTS). Ravi and Priya are people in a
browser. The controller, Postgres, the apply engine and the reconciler are the same code the
tests run; only the participants change:

- Aria publishes `aria-voice` (her TTS) and `hold-music` (self-made music, generated below).
- Aria hears only what the controller subscribes her to (Ravi in TALKING, Priya in BRIEFING).
- The LLM tool `request_transfer` replaces the test harness's `transfer_requested`.
- The LLM tool `complete_transfer`, or Priya's "Put through" button, sends `briefing_done`.
- Priya is "dialed" by a WebDialer: her browser page rings, and she joins when she answers.

Run from the repo root (see demo/README.md):

    demo/.venv/Scripts/python demo/voice_demo.py

Then open http://localhost:8090/?as=patient, http://localhost:8090/?as=nurse and
http://localhost:8090/?as=monitor.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import re
import sys
import time
import uuid
from pathlib import Path

import numpy as np
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from livekit import api, rtc  # noqa: E402
from livekit.agents import Agent, AgentSession, function_tool, utils  # noqa: E402
from livekit.agents.voice import io  # noqa: E402
from livekit.agents.voice.room_io._output import _ParticipantAudioOutput  # noqa: E402
from livekit.plugins import deepgram, groq, silero  # noqa: E402

from wt.agent.aria import Aria  # noqa: E402
from wt.bots.base import token  # noqa: E402
from wt.config import settings as base_settings  # noqa: E402
from wt.db import Db  # noqa: E402
from wt.phases import Event, Phase, routing_for  # noqa: E402
from wt.trace import Trace  # noqa: E402
from wt.tracks import Identities  # noqa: E402

log = logging.getLogger("demo")

PORT = int(os.environ.get("DEMO_PORT", "8090"))
# A real briefing takes longer than a tone bot's, so the demo uses longer timers.
CFG = dataclasses.replace(
    base_settings,
    ring_timeout_s=float(os.environ.get("DEMO_RING_TIMEOUT_S", "30")),
    briefing_deadline_s=float(os.environ.get("DEMO_BRIEFING_DEADLINE_S", "300")),
    caller_grace_s=float(os.environ.get("DEMO_CALLER_GRACE_S", "5")),
)
SR = 48000

CALLER_PROMPT = """You are Aria, the voice assistant of the patient-support line for Zentrovir, a \
fictional medication. Everything here is a demo with made-up people.

Speak in short, warm sentences: one or two per turn. Plain spoken words only: never markdown,
lists, headings or asterisks.
You help with refills, dosing schedules and general questions about the program. You never give
medical advice.

If the caller mentions any possible side effect (for example a rash, dizziness, swelling, nausea),
or asks to speak to a nurse or a person, call the tool request_transfer at once. Do not say anything
before calling it; the tool tells the caller to hold."""

BRIEFING_PROMPT = """You are Aria. You are now on a PRIVATE line with Priya, a nurse on the \
patient-support team. The caller, Ravi, is on hold listening to music and cannot hear you.

Brief Priya like a colleague in two or three sentences: who is calling, the possible side effect,
and when it started. Use ONLY facts the caller actually said in this conversation. Never add a dose,
an age, a history or any other detail he did not say; if Priya asks for one, say the caller did not
mention it. Then answer her questions briefly.

Speak in plain sentences: never markdown, lists, headings or asterisks. Ravi is on hold: never say
he is on the line with you.

Call the tool complete_transfer ONLY when Priya clearly asks you to put the caller through or
connect him. Greetings, "okay", "hello" or silence are not a request; just wait."""

CONNECT_WORDS = re.compile(r"(put|connect|through|transfer|go ahead|send him|patch)", re.I)
HOLD_LINE = "I'm going to bring in one of our nurses. Please hold for a moment."


# ----------------------------------------------------------------------------- audio


class HoldMusic:
    """Self-made hold music (a soft arpeggio of sine notes), published as `hold-music`."""

    def __init__(self, room: rtc.Room):
        self.room = room
        self.source = rtc.AudioSource(SR, 1, queue_size_ms=100)
        self.track = rtc.LocalAudioTrack.create_audio_track("hold-music", self.source)
        self.buf = self._compose()
        self._task: asyncio.Task | None = None

    @staticmethod
    def _compose() -> np.ndarray:
        def hz(midi: int) -> float:
            return 440.0 * 2 ** ((midi - 69) / 12)

        chords = [(60, 64, 67, 72), (57, 60, 64, 69), (53, 57, 60, 65), (55, 59, 62, 67)]  # C Am F G
        note_s = 0.3
        n = int(SR * note_s)
        t = np.arange(n) / SR
        env = np.minimum(1.0, t / 0.02) * np.exp(-3.0 * t)
        out = []
        for chord in chords:
            for _ in range(2):
                for m in chord:
                    f = hz(m)
                    out.append(env * (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(2 * np.pi * 2 * f * t)))
        x = np.concatenate(out)
        return (0.12 * 32767 * x / np.abs(x).max()).astype(np.int16)

    async def start(self):
        self._task = asyncio.create_task(self._loop())
        await self.room.local_participant.publish_track(
            self.track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))

    async def _loop(self):
        n, i = SR // 100, 0
        while True:
            chunk = np.take(self.buf, range(i, i + n), mode="wrap")
            i = (i + n) % len(self.buf)
            await self.source.capture_frame(rtc.AudioFrame(chunk.tobytes(), SR, 1, n))

    async def stop(self):
        if self._task:
            self._task.cancel()


class AriaVoiceOutput(_ParticipantAudioOutput):
    """The agent's TTS audio, published as `aria-voice`. The stock RoomIO output waits until
    someone subscribes before it lets audio through; here the controller decides who hears Aria,
    so the track is ready as soon as it is published."""

    def __init__(self, room: rtc.Room):
        super().__init__(room, sample_rate=SR, num_channels=1, track_name="aria-voice",
                         track_publish_options=rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))

    async def _publish_track(self) -> None:
        async with self._lock:
            track = rtc.LocalAudioTrack.create_audio_track(self._track_name, self._audio_source)
            self._publication = await self._room.local_participant.publish_track(track, self._publish_options)
            if not self._subscribed_fut.done():
                self._subscribed_fut.set_result(None)


class AriaEars(io.AudioInput):
    """Aria's audio input. Frames are passed to the agent only from a track the current phase lets
    Aria hear (routing_for(phase)["aria"]), so the agent never acts on audio it should not have."""

    def __init__(self, allowed):
        super().__init__(label="aria-ears")
        self.allowed = allowed
        self.q: asyncio.Queue[rtc.AudioFrame] = asyncio.Queue(maxsize=300)
        self.readers: dict[str, asyncio.Task] = {}

    def attach(self, track: rtc.Track, name: str, sid: str):
        r = self.readers.get(sid)
        if r and not r.done():
            return
        self.readers[sid] = asyncio.create_task(self._read(track, name))

    async def _read(self, track: rtc.Track, name: str):
        stream = rtc.AudioStream(track, sample_rate=16000, num_channels=1)
        try:
            async for ev in stream:
                if not self.allowed(name):
                    continue
                if self.q.full():
                    self.q.get_nowait()
                self.q.put_nowait(ev.frame)
        finally:
            await stream.aclose()

    async def __anext__(self) -> rtc.AudioFrame:
        return await self.q.get()

    def flush(self):
        """Drop queued audio from the previous phase's speaker."""
        while not self.q.empty():
            self.q.get_nowait()

    def close(self):
        for r in self.readers.values():
            r.cancel()


# ----------------------------------------------------------------------------- dialer


class WebDialer:
    """'Dialing' Priya rings her browser page; she joins the room when she answers."""

    def __init__(self, lk: api.LiveKitAPI, ids: Identities, trace: Trace, state: dict):
        self.lk, self.ids, self.trace, self.state = lk, ids, trace, state

    async def dial(self, call_id: str, room: str) -> None:
        self.trace.emit("dial", call_id=call_id, behaviour="web")
        self.state["ringing"] = True

    async def hangup(self, call_id: str, room: str) -> None:
        self.state["ringing"] = False
        identity = self.ids.of("priya")
        try:
            await self.lk.room.remove_participant(api.RoomParticipantIdentity(room=room, identity=identity))
            removed = True
        except api.ServerError:
            removed = False
        self.trace.emit("hangup", call_id=call_id, identity=identity, removed=removed)


# ----------------------------------------------------------------------------- Aria


class VoiceAria(Aria):
    """Aria with a voice: same controller and event wiring as the test-mode Aria, but real audio."""

    def __init__(self, *, ears: AriaEars, on_track, **kw):
        super().__init__(**kw)
        self.ears, self.on_track = ears, on_track
        self.music: HoldMusic | None = None
        self.output: AriaVoiceOutput | None = None
        # Set when Aria's connection to LiveKit is gone for good (e.g. the server restarted).
        self.lost = asyncio.Event()

    async def start(self, *, create_call: bool = True):
        await self.db.create_call(self.call_id, self.room_name)
        self.trace.emit("call_created", call_id=self.call_id, phase="TALKING", version=1)
        self.room = rtc.Room()
        self.controller.view = self.view
        self._wire(self.room)

        @self.room.on("track_subscribed")
        def _ts(track: rtc.Track, pub: rtc.RemoteTrackPublication, p: rtc.RemoteParticipant):
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                self.ears.attach(track, pub.name, pub.sid)
                self.on_track(pub.name)

        @self.room.on("disconnected")
        def _gone(reason):
            log.warning("Aria lost her LiveKit connection (%s)", reason)
            self.lost.set()

        await self.room.connect(CFG.livekit_url, token(self.identity, self.room_name),
                                rtc.RoomOptions(auto_subscribe=False))
        self.music = HoldMusic(self.room)
        await self.music.start()
        self.output = AriaVoiceOutput(self.room)
        await self.output.start()
        self.trace.emit("bot", call_id=self.call_id, who="aria", ev="joined", mode="voice")
        self.controller.start_periodic()
        await self.controller.handle(Event.PARTICIPANT_CONNECTED)

    async def stop(self):
        await self.controller.stop()
        self.ears.close()
        if self.music:
            await self.music.stop()
        if self.output:
            await self.output.aclose()
        if self.room:
            await self.room.disconnect()


class AriaAgent(Agent):
    def __init__(self, call: "DemoCall"):
        super().__init__(instructions=CALLER_PROMPT)
        self.call = call

    @function_tool
    async def request_transfer(self, reason: str) -> str | None:
        """Put the caller on hold and bring in a nurse. Call this as soon as the caller mentions a
        possible side effect or asks for a nurse or a person.

        Args:
            reason: One short line on why, for example "rash since starting the new dose".
        """
        return self.call.begin_transfer(reason)

    @function_tool
    async def complete_transfer(self) -> str | None:
        """Connect the caller to the nurse. Call this only on the private line with the nurse,
        when she says to put the caller through."""
        return self.call.finish_briefing()


# ----------------------------------------------------------------------------- one call


class DemoCall:
    def __init__(self, n: int, db: Db, lk: api.LiveKitAPI, state: dict):
        self.call_id = f"demo-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}"
        self.room_name = f"demo-room-{n}"
        self.db, self.lk, self.state = db, lk, state
        self.ids = Identities()
        self.trace = Trace(ROOT / "traces" / f"{self.call_id}.jsonl")
        self.ears = AriaEars(self._aria_may_hear)
        self.aria = VoiceAria(ears=self.ears, on_track=self._on_track, call_id=self.call_id,
                              room_name=self.room_name, ids=self.ids, db=db, lk=lk, trace=self.trace,
                              dialer=WebDialer(lk, self.ids, self.trace, state), cfg=CFG)
        self.session: AgentSession | None = None
        self.agent: AriaAgent | None = None
        self.greeted = False
        self.last_priya = ""
        self.patient_lines = 0                    # caller utterances so far
        self.lines_at_cancel: int | None = None   # patient_lines when a transfer was last cancelled
        self._tasks: set[asyncio.Task] = set()

    @property
    def phase(self) -> Phase:
        return self.aria.controller.phase_cache or Phase.TALKING

    def _aria_may_hear(self, track_name: str) -> bool:
        p = self.phase
        return p != Phase.DONE and track_name in routing_for(p)["aria"]

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _say_line(self, who: str, text: str):
        self.state["transcript"].append({"t": time.time(), "phase": self.phase.value, "who": who, "text": text})
        del self.state["transcript"][:-40]
        if who != "system":
            self.trace.emit("transcript", call_id=self.call_id, phase=self.phase.value, who=who, text=text)

    # ---- events from the agent / browser

    def _on_track(self, name: str):
        if name == "ravi-voice" and not self.greeted and self.phase == Phase.TALKING and self.session:
            self.greeted = True
            self.session.generate_reply(instructions="Greet the caller, say you are Aria from the "
                                                     "Zentrovir support line, and ask how you can help.")

    def begin_transfer(self, reason: str) -> str | None:
        if self.phase != Phase.TALKING:
            return None
        # After a cancelled transfer the LLM still sees the side effect in its history and tends to
        # ask for the nurse again at once. Transfer again only after the caller has spoken again.
        if self.lines_at_cancel is not None and self.patient_lines == self.lines_at_cancel:
            self.trace.emit("demo", call_id=self.call_id, ev="request_transfer_refused", reason=reason)
            return ("Not done: the transfer just failed and a nurse will call back. "
                    "Transfer again only if the caller asks again.")
        self.trace.emit("demo", call_id=self.call_id, ev="request_transfer", reason=reason)

        async def run():
            speech = self.session.say(HOLD_LINE, allow_interruptions=False)
            await speech.wait_for_playout()
            await asyncio.sleep(0.3)
            await self.aria.controller.handle(Event.TRANSFER_REQUESTED)
        self._spawn(run())
        return None

    def finish_briefing(self) -> str | None:
        if self.phase != Phase.BRIEFING:
            return None
        # LLMs sometimes call this unprompted. Connect only if the nurse's last words ask for it;
        # her "Put him through" button always works.
        if not CONNECT_WORDS.search(self.last_priya):
            self.trace.emit("demo", call_id=self.call_id, ev="complete_transfer_refused", last=self.last_priya)
            return "Not done: Priya has not asked to connect the caller. Wait for her to ask."
        self.trace.emit("demo", call_id=self.call_id, ev="complete_transfer")

        async def run():
            speech = self.session.say("Okay, connecting you now.", allow_interruptions=False)
            await speech.wait_for_playout()
            await self.aria.controller.handle(Event.BRIEFING_DONE)
        self._spawn(run())
        return None

    async def decline(self):
        self.state["ringing"] = False
        await self.aria.controller.handle(Event.HUMAN_DECLINED)

    # ---- phase changes

    async def _on_phase(self, old: Phase, new: Phase):
        s, a = self.session, self.agent
        self.ears.flush()
        self.state["phase"] = new.value
        self.state["routing"] = {} if new == Phase.DONE else {k: sorted(v) for k, v in routing_for(new).items()}
        if new in (Phase.HOLD, Phase.CONNECTED, Phase.DONE):
            s.interrupt()
        if new == Phase.BRIEFING:
            self.state["ringing"] = False
            await a.update_instructions(BRIEFING_PROMPT)
            await asyncio.sleep(0.8)  # let Priya's subscription to aria-voice land first
            s.generate_reply(instructions="Priya the nurse just answered. Brief her now.")
        elif new == Phase.TALKING and old in (Phase.DIALING, Phase.BRIEFING):
            self.state["ringing"] = False
            self.lines_at_cancel = self.patient_lines
            await a.update_instructions(CALLER_PROMPT)
            last = (self.trace.of("transition") or [{}])[-1].get("event", "")
            s.generate_reply(instructions=f"You are back with the caller Ravi. The transfer did not happen "
                                          f"(reason code: {last}). Apologise briefly, say a nurse will call "
                                          f"him back, and ask if there is anything else. Do not call "
                                          f"request_transfer in this reply.")
        elif new == Phase.TALKING and old == Phase.CONNECTED:
            await a.update_instructions(CALLER_PROMPT)
            s.generate_reply(instructions="The nurse has left the call and you are back with Ravi. "
                                          "Ask if there is anything else you can help with.")

    async def _watch_phase(self):
        last = Phase.TALKING
        seen = 0
        while True:
            # Every transition, even one that lasts a few ms (HOLD -> DIALING), from the controller's trace.
            trs = self.trace.of("transition")
            for r in trs[seen:]:
                self._say_line("system", f"phase {r['from']} -> {r['to']} ({r['event']})")
            seen = len(trs)
            call = await self.db.get_call(self.call_id)
            p = call.phase if call else Phase.DONE
            if p != last:
                try:
                    await self._on_phase(last, p)
                except Exception:
                    log.exception("phase handler failed")
                last = p
            if p == Phase.DONE:
                return
            if self.aria.lost.is_set():
                # LiveKit dropped the room (server restart): end this call so main() starts a fresh one.
                self._say_line("system", "The agent lost the connection to LiveKit; starting a new call")
                return
            await asyncio.sleep(0.1)

    # ---- lifecycle

    def _stt(self):
        if os.environ.get("DEEPGRAM_API_KEY"):
            return deepgram.STT()
        return groq.STT()

    def _tts(self):
        if os.environ.get("DEEPGRAM_API_KEY"):
            return deepgram.TTS(model=os.environ.get("DEMO_TTS_VOICE", "aura-2-thalia-en"))
        return groq.TTS()

    def _llm(self):
        model = os.environ.get("DEMO_LLM_MODEL")
        return groq.LLM(model=model) if model else groq.LLM()

    async def run(self):
        self.state.update(call_id=self.call_id, room=self.room_name, phase="TALKING", ringing=False,
                          transcript=[], routing={k: sorted(v) for k, v in routing_for(Phase.TALKING).items()})
        self.session = AgentSession(stt=self._stt(), llm=self._llm(), tts=self._tts(), vad=silero.VAD.load())
        self.session.input.audio = self.ears
        await self.aria.start()
        self.session.output.audio = self.aria.output
        self.agent = AriaAgent(self)

        @self.session.on("conversation_item_added")
        def _item(ev):
            text = ev.item.text_content if hasattr(ev.item, "text_content") else None
            if not text:
                return
            if ev.item.role == "user" and self.phase == Phase.BRIEFING:
                self.last_priya = text
            elif ev.item.role == "user":
                self.patient_lines += 1
            # On-screen labels are roles (Patient / Nurse / Agent); the voices still use the names.
            listener = "Nurse (private)" if self.phase == Phase.BRIEFING else "Patient"
            who = f"Agent -> {listener}" if ev.item.role == "assistant" else \
                ("Nurse" if self.phase == Phase.BRIEFING else "Patient")
            self._say_line(who, text)

        await self.session.start(self.agent, record=False)
        log.info("call %s ready in room %s", self.call_id, self.room_name)
        try:
            await self._watch_phase()
        finally:
            for t in list(self._tasks):
                t.cancel()
            await self.session.aclose()
            await self.aria.stop()
            self.trace.close()
            log.info("call %s ended; trace %s", self.call_id, self.trace.path)


# ----------------------------------------------------------------------------- web


def make_app(state: dict, current: dict) -> web.Application:
    page = ROOT / "demo" / "web" / "index.html"

    async def index(_):
        # Read on every request, so edits to the page show up on reload without a restart.
        return web.Response(text=page.read_text(encoding="utf-8"), content_type="text/html")

    async def tok(req: web.Request):
        role = req.query.get("role")
        if role not in ("ravi", "priya") or not state.get("room"):
            return web.json_response({"error": "bad role or no call"}, status=400)
        return web.json_response({"url": CFG.livekit_url, "room": state["room"],
                                  "token": token(role, state["room"])})

    async def get_state(_):
        return web.json_response(state)

    async def decline(_):
        call: DemoCall | None = current.get("call")
        if call:
            await call.decline()
        return web.json_response({"ok": True})

    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/token", tok), web.get("/api/state", get_state),
                    web.post("/api/decline", decline)])
    return app


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not os.environ.get("GROQ_API_KEY"):
        sys.exit("GROQ_API_KEY is not set. Add it to .env in the repo root (see demo/README.md).")
    state: dict = {"phase": None, "ringing": False, "transcript": []}
    current: dict = {}
    db = await Db.connect(CFG.database_url)
    await db.migrate()
    lk = api.LiveKitAPI(CFG.http_url, CFG.api_key, CFG.api_secret)
    runner = web.AppRunner(make_app(state, current))
    await runner.setup()
    await web.TCPSite(runner, "localhost", PORT).start()
    print(f"\n  Patient: http://localhost:{PORT}/?as=patient\n  Nurse:   http://localhost:{PORT}/?as=nurse\n"
          f"  Monitor: http://localhost:{PORT}/?as=monitor\n", flush=True)
    async with utils.http_context.open():
        n = 0
        try:
            while True:
                n += 1
                call = DemoCall(n, db, lk, state)
                current["call"] = call
                try:
                    await call.run()
                except Exception:
                    # Usually LiveKit is down or still restarting: clean up and try again shortly.
                    log.exception("call %s failed; retrying in 3s (is LiveKit running?)", call.call_id)
                    with contextlib.suppress(Exception):
                        if call.session:
                            await call.session.aclose()
                    with contextlib.suppress(Exception):
                        await call.aria.stop()
                    await asyncio.sleep(3.0)
                    continue
                await asyncio.sleep(1.0)
        finally:
            await runner.cleanup()
            await lk.aclose()
            await db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
