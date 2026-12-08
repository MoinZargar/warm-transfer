"""Reset-leak spike: tones, FFT probe, UpdateSubscriptions, and the reset leak.

Not production code. It answers the open questions about LiveKit behaviour with real runs:
  1. Can one bot publish a tone and another receive it (and tell tones apart)?
  2. What does RoomService.UpdateSubscriptions look like, and does it work?
  3. After a reset, do default subscriptions come back (the "reset leak")?

Setup per trial (fresh room each time):
  - "aria" joins with auto_subscribe OFF, publishes aria-voice (1000 Hz) and hold-music (440 Hz).
  - "ravi" joins with auto_subscribe ON (like a real client), publishes ravi-voice (300 Hz),
    and runs an FFT probe on every audio track it receives.
  - Server API unsubscribes ravi from aria-voice (he should hear only hold-music),
    and subscribes aria to ravi-voice.
  - Then one reset is injected, and nothing re-applies routing afterwards (no reconciler).
    We watch for OBSERVE_S seconds whether ravi hears 1000 Hz (aria-voice) again,
    and whether aria still hears 300 Hz.

Run: .venv/Scripts/python spikes/reset_leak_spike.py [--trials N]
Writes raw results to reports/reset-leak/<utc-timestamp>.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from livekit import api, rtc

load_dotenv()
URL = os.environ.get("LIVEKIT_URL", "ws://localhost:7880")
HTTP_URL = URL.replace("ws://", "http://").replace("wss://", "https://")
KEY = os.environ.get("LIVEKIT_API_KEY", "devkey")
SECRET = os.environ.get("LIVEKIT_API_SECRET", "secret")

SR = 48000
TONES = {"ravi-voice": 300.0, "hold-music": 440.0, "priya-voice": 700.0, "aria-voice": 1000.0}
FREQ_TO_NAME = {v: k for k, v in TONES.items()}
AMP = 0.3                 # tone amplitude, fraction of full scale
DETECT_THRESHOLD = 0.05   # detected amplitude (same scale) above which a tone counts as heard
WINDOW_MS = 20
OBSERVE_S = 4.0
TRIAL_TIMEOUT_S = 30.0

T0 = time.monotonic()


def now_ms() -> float:
    return (time.monotonic() - T0) * 1000.0


def token(identity: str, room: str) -> str:
    return (
        api.AccessToken(KEY, SECRET)
        .with_identity(identity)
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .to_jwt()
    )


# ---------------------------------------------------------------- tone publisher

class Tone:
    """Publishes a continuous sine tone as a named audio track."""

    def __init__(self, room: rtc.Room, name: str, freq: float):
        self.room, self.name, self.freq = room, name, freq
        self.source = rtc.AudioSource(SR, 1, queue_size_ms=100)
        self.track = rtc.LocalAudioTrack.create_audio_track(name, self.source)
        self.pub: rtc.LocalTrackPublication | None = None
        self._task: asyncio.Task | None = None
        self._phase = 0.0

    async def start(self) -> str:
        self._task = asyncio.create_task(self._loop())
        self.pub = await self.room.local_participant.publish_track(
            self.track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        return self.pub.sid

    async def _loop(self):
        n = SR // 100  # 10 ms
        step = 2 * np.pi * self.freq / SR
        while True:
            ph = self._phase + step * np.arange(n)
            self._phase = float((self._phase + step * n) % (2 * np.pi))
            samples = (AMP * 32767 * np.sin(ph)).astype(np.int16)
            frame = rtc.AudioFrame(samples.tobytes(), SR, 1, n)
            await self.source.capture_frame(frame)

    async def stop(self):
        if self._task:
            self._task.cancel()


# ---------------------------------------------------------------- FFT probe

def detect_tones(samples: np.ndarray) -> list[float]:
    """Return the known tone frequencies present in one window (FFT, Hann, zero-padded to 5 Hz bins)."""
    x = samples.astype(np.float64) / 32768.0
    w = np.hanning(len(x))
    nfft = SR // 5
    spec = np.abs(np.fft.rfft(x * w, n=nfft)) * 2.0 / w.sum()
    freqs = np.fft.rfftfreq(nfft, 1.0 / SR)
    found = []
    for f in TONES.values():
        band = (freqs > f - 20) & (freqs < f + 20)
        if spec[band].max() > DETECT_THRESHOLD:
            found.append(f)
    return found


def fr_crosstalk(track_name: str, tones: list[float]) -> bool:
    own = TONES.get(track_name)
    return any(t != own for t in tones)


def track_tone_counts(probe, since_ms: float) -> dict:
    """Per received track name: how many frames carried each tone, after since_ms."""
    out: dict = {}
    for fr in probe.frames:
        if fr["t_ms"] >= since_ms:
            d = out.setdefault(fr["track"], {"frames": 0})
            d["frames"] += 1
            for t in fr["tones"]:
                d[str(int(t))] = d.get(str(int(t)), 0) + 1
    return out


@dataclass
class Probe:
    """Records, per received 20 ms frame, which tones were in it. Evidence comes from audio, not track names."""

    who: str
    frames: list[dict] = field(default_factory=list)   # {t_ms, track, tones}
    events: list[dict] = field(default_factory=list)   # subscription events, reconnects
    tasks: list[asyncio.Task] = field(default_factory=list)
    n_frames: int = 0
    crosstalk: int = 0      # frames where a tone other than the track's own tone was detected

    def attach(self, room: rtc.Room):
        @room.on("track_subscribed")
        def _sub(track, pub, participant):
            self.events.append({"t_ms": now_ms(), "ev": "track_subscribed", "from": participant.identity,
                                "track": pub.name, "sid": pub.sid})
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                self.tasks.append(asyncio.create_task(self._read(track, pub.name)))

        @room.on("track_unsubscribed")
        def _unsub(track, pub, participant):
            self.events.append({"t_ms": now_ms(), "ev": "track_unsubscribed", "from": participant.identity,
                                "track": pub.name, "sid": pub.sid})

        for ev in ("reconnecting", "reconnected"):
            room.on(ev, (lambda e: (lambda *a: self.events.append({"t_ms": now_ms(), "ev": e})))(ev))

    async def _read(self, track, name):
        stream = rtc.AudioStream(track, sample_rate=SR, num_channels=1, frame_size_ms=WINDOW_MS)
        try:
            async for ev in stream:
                f = ev.frame
                s = np.frombuffer(f.data, dtype=np.int16)
                self.frames.append({"t_ms": now_ms(), "track": name, "tones": detect_tones(s)})
                if fr_crosstalk(name, self.frames[-1]["tones"]):
                    self.crosstalk += 1
                self.n_frames += 1
        except asyncio.CancelledError:
            pass
        finally:
            await stream.aclose()

    def heard(self, freq: float, start_ms: float, end_ms: float = float("inf")) -> list[float]:
        return [fr["t_ms"] for fr in self.frames if start_ms <= fr["t_ms"] < end_ms and freq in fr["tones"]]

    async def close(self):
        for t in self.tasks:
            t.cancel()


# ---------------------------------------------------------------- server API helpers

async def sids(lk: api.LiveKitAPI, room: str) -> dict[tuple[str, str], str]:
    res = await lk.room.list_participants(api.ListParticipantsRequest(room=room))
    return {(p.identity, t.name): t.sid for p in res.participants for t in p.tracks}


async def update_subs(lk: api.LiveKitAPI, room: str, identity: str, track_sids: list[str], subscribe: bool) -> float:
    t = now_ms()
    await lk.room.update_subscriptions(
        api.UpdateSubscriptionsRequest(room=room, identity=identity, track_sids=track_sids, subscribe=subscribe)
    )
    return now_ms() - t


async def wait_for(cond, timeout=5.0, step=0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(step)
    return False


def first_after(ts: list[float], t: float) -> float | None:
    later = [x for x in ts if x >= t]
    return min(later) if later else None


def last_window_has(probe: Probe, freq: float, end_ms: float, span_ms: float = 500) -> bool:
    return bool(probe.heard(freq, end_ms - span_ms, end_ms))


# ---------------------------------------------------------------- one trial

async def trial(lk: api.LiveKitAPI, reset: str) -> dict:
    room_name = f"spike-{reset}-{uuid.uuid4().hex[:6]}"
    out: dict = {"reset": reset, "room": room_name}

    aria = rtc.Room()
    aria_probe = Probe("aria")
    aria_probe.attach(aria)
    await aria.connect(URL, token("aria", room_name), rtc.RoomOptions(auto_subscribe=False))
    aria_voice, music = Tone(aria, "aria-voice", 1000), Tone(aria, "hold-music", 440)
    await aria_voice.start()
    await music.start()

    ravi = rtc.Room()
    ravi_probe = Probe("ravi")
    ravi_probe.attach(ravi)
    await ravi.connect(URL, token("ravi", room_name), rtc.RoomOptions(auto_subscribe=True))
    ravi_voice = Tone(ravi, "ravi-voice", 300)
    await ravi_voice.start()

    # Baseline: ravi auto-subscribes and should hear both of aria's tones.
    ok = await wait_for(lambda: ravi_probe.heard(1000, 0) and ravi_probe.heard(440, 0), timeout=8)
    out["baseline_ravi_hears_both"] = ok
    t_base = now_ms()

    # Selective routing via server API: ravi hears only hold-music, aria hears ravi-voice.
    m = {}

    async def _have_all():
        nonlocal m
        m = await sids(lk, room_name)
        return all(k in m for k in (("aria", "aria-voice"), ("aria", "hold-music"), ("ravi", "ravi-voice")))

    end = time.monotonic() + 5
    while not await _have_all() and time.monotonic() < end:
        await asyncio.sleep(0.05)
    out["sids_before"] = {f"{k[0]}/{k[1]}": v for k, v in m.items()}
    t_unsub = now_ms()
    out["api_unsub_ms"] = await update_subs(lk, room_name, "ravi", [m[("aria", "aria-voice")]], False)
    out["api_sub_aria_ms"] = await update_subs(lk, room_name, "aria", [m[("ravi", "ravi-voice")]], True)
    await asyncio.sleep(1.5)
    heard_after_unsub = ravi_probe.heard(1000, t_unsub)
    out["unsub_effect_ms"] = (max(heard_after_unsub) - t_unsub) if heard_after_unsub else 0.0
    t_sel = now_ms()
    await asyncio.sleep(1.0)
    out["selective_ravi_hears_aria_voice"] = bool(ravi_probe.heard(1000, t_sel))
    out["selective_ravi_hears_music"] = bool(ravi_probe.heard(440, t_sel))
    out["selective_aria_hears_ravi"] = bool(aria_probe.heard(300, t_sel))

    # Inject the reset. Nothing re-applies routing afterwards.
    t_reset = now_ms()
    if reset == "none":
        pass
    elif reset == "ravi_resume":
        await ravi.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_SIGNAL_RECONNECT)
    elif reset == "ravi_full_reconnect_sdk":
        await ravi.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_FULL_RECONNECT)
    elif reset == "ravi_rejoin":
        await ravi_voice.stop()
        await ravi_probe.close()
        await ravi.disconnect()
        ravi = rtc.Room()
        ravi_probe.attach(ravi)
        await ravi.connect(URL, token("ravi", room_name), rtc.RoomOptions(auto_subscribe=True))
        ravi_voice = Tone(ravi, "ravi-voice", 300)
        await ravi_voice.start()
    elif reset == "aria_republish_voice":
        await aria.local_participant.unpublish_track(aria_voice.pub.sid)
        await aria_voice.stop()
        aria_voice = Tone(aria, "aria-voice", 1000)
        await aria_voice.start()
    elif reset == "aria_full_reconnect_sdk":
        await aria.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_FULL_RECONNECT)
    elif reset == "aria_resume":
        await aria.simulate_scenario(rtc.SimulateScenarioKind.SIMULATE_SIGNAL_RECONNECT)
    else:
        raise ValueError(reset)
    out["reset_call_ms"] = now_ms() - t_reset

    await asyncio.sleep(OBSERVE_S)
    t_end = now_ms()
    leak = ravi_probe.heard(1000, t_reset)
    out["leak_ravi_hears_aria_voice"] = bool(leak)
    out["leak_first_ms_after_reset"] = (min(leak) - t_reset) if leak else None
    out["leak_still_at_end"] = last_window_has(ravi_probe, 1000, t_end)
    out["ravi_hears_music_at_end"] = last_window_has(ravi_probe, 440, t_end)
    out["aria_hears_ravi_at_end"] = last_window_has(aria_probe, 300, t_end)
    m2 = await sids(lk, room_name)
    out["sids_after"] = {f"{k[0]}/{k[1]}": v for k, v in m2.items()}
    out["sids_changed"] = sorted(k for k in out["sids_after"] if out["sids_before"].get(k) != out["sids_after"][k])
    out["frames"] = {"ravi": ravi_probe.n_frames, "aria": aria_probe.n_frames}
    out["crosstalk_frames"] = {"ravi": ravi_probe.crosstalk, "aria": aria_probe.crosstalk}
    out["ravi_track_tones_after_reset"] = track_tone_counts(ravi_probe, t_reset)
    out["ravi_events"] = [e for e in ravi_probe.events if e["t_ms"] >= t_base]
    out["aria_events"] = [e for e in aria_probe.events if e["t_ms"] >= t_base]
    for e in out["ravi_events"] + out["aria_events"]:
        e["t_ms"] = round(e["t_ms"] - t_reset, 1)  # relative to reset

    for t in (aria_voice, music, ravi_voice):
        await t.stop()
    await ravi_probe.close()
    await aria_probe.close()
    await ravi.disconnect()
    await aria.disconnect()
    await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
    return out


# ---------------------------------------------------------------- API edge checks

async def api_edges(lk: api.LiveKitAPI) -> dict:
    """UpdateSubscriptions on unknown identity / unknown sid / missing room: what happens?"""
    room_name = f"spike-edges-{uuid.uuid4().hex[:6]}"
    aria = rtc.Room()
    await aria.connect(URL, token("aria", room_name), rtc.RoomOptions(auto_subscribe=False))
    tone = Tone(aria, "aria-voice", 1000)
    sid = await tone.start()
    res = {}

    async def attempt(label, **kw):
        try:
            t = now_ms()
            await asyncio.wait_for(lk.room.update_subscriptions(api.UpdateSubscriptionsRequest(**kw)), 15)
            res[label] = f"ok ({now_ms() - t:.0f} ms)"
        except asyncio.TimeoutError:
            res[label] = "timeout after 15 s"
        except Exception as e:  # record exact error text
            res[label] = f"{type(e).__name__}: {e}"

    await attempt("unknown_identity", room=room_name, identity="nobody", track_sids=[sid], subscribe=True)
    await attempt("unknown_track_sid", room=room_name, identity="aria", track_sids=["TR_doesnotexist"], subscribe=True)
    await attempt("missing_room", room="no-such-room", identity="aria", track_sids=[sid], subscribe=True)
    await attempt("empty_track_sids", room=room_name, identity="aria", track_sids=[], subscribe=False)
    p = await lk.room.get_participant(api.RoomParticipantIdentity(room=room_name, identity="aria"))
    res["participant_info_fields"] = [f.name for f in p.DESCRIPTOR.fields]
    await tone.stop()
    await aria.disconnect()
    await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
    return res


# ---------------------------------------------------------------- main

RESETS = [
    "none",
    "ravi_resume",
    "ravi_full_reconnect_sdk",
    "ravi_rejoin",
    "aria_republish_voice",
    "aria_resume",
    "aria_full_reconnect_sdk",
]


def machine_info() -> dict:
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception as e:
            return f"err: {e}"

    return {
        "os": platform.platform(),
        "cpu": platform.processor(),
        "python": platform.python_version(),
        "docker": run(["docker", "version", "--format", "{{.Server.Version}}"]),
        "livekit_server": run(["docker", "compose", "exec", "-T", "livekit", "/livekit-server", "--version"]),
    }


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--only", nargs="*", default=None)
    args = ap.parse_args()

    lk = api.LiveKitAPI(HTTP_URL, KEY, SECRET)
    report = {"started_utc": datetime.now(timezone.utc).isoformat(), "machine": machine_info(),
              "params": {"amp": AMP, "threshold": DETECT_THRESHOLD, "window_ms": WINDOW_MS, "observe_s": OBSERVE_S},
              "edges": None, "trials": []}
    try:
        report["edges"] = await asyncio.wait_for(api_edges(lk), 90)
    except Exception as e:
        report["edges"] = {"error": f"{type(e).__name__}: {e}"}
    print("edges:", json.dumps(report["edges"]), flush=True)
    out_dir = Path(__file__).resolve().parent.parent / "reports" / "reset-leak"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    jsonl = (out_dir / f"{stamp}.trials.jsonl").open("w")
    for reset in args.only or RESETS:
        for i in range(args.trials):
            try:
                r = await asyncio.wait_for(trial(lk, reset), TRIAL_TIMEOUT_S)
            except asyncio.TimeoutError:
                r = {"reset": reset, "error": f"trial timeout after {TRIAL_TIMEOUT_S} s"}
            except Exception as e:
                r = {"reset": reset, "error": f"{type(e).__name__}: {e}"}
            r["i"] = i
            report["trials"].append(r)
            jsonl.write(json.dumps(r) + "\n")
            jsonl.flush()
            print(json.dumps({k: r.get(k) for k in (
                "reset", "i", "error", "baseline_ravi_hears_both", "selective_ravi_hears_aria_voice",
                "selective_ravi_hears_music", "selective_aria_hears_ravi", "leak_ravi_hears_aria_voice",
                "leak_first_ms_after_reset", "leak_still_at_end", "ravi_hears_music_at_end",
                "aria_hears_ravi_at_end", "sids_changed", "api_unsub_ms", "unsub_effect_ms", "crosstalk_frames", "frames")}), flush=True)
    await lk.aclose()

    jsonl.close()
    path = out_dir / f"{stamp}.json"
    path.write_text(json.dumps(report, indent=2))
    print("edges:", json.dumps(report["edges"], indent=2))
    print("wrote", path)


if __name__ == "__main__":
    asyncio.run(main())
