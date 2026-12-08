"""FFT probe: proves from real audio which tones a participant hears.

Each received audio stream is FFT'd per 20 ms frame. Detected tones update a shared
"last seen" clock. Every 20 ms a sampler writes one probe record with the union of
tones seen in the last HOLD_MS. The evidence is the tone, not the track name.

Why a union, not per stream: in the reset-leak spike, after a publisher's full reconnect, the Python SDK
sometimes delivered frames of both remote tracks into each stream and ~2x the expected
frame count (see v1-implementation.md, "Findings: reset leak and LiveKit API"). A real client plays the mix of
all its streams, so the union is what the person would hear, and it is unaffected by
which stream a frame arrived on. Per-stream frame rates are still logged to flag it.
"""

from __future__ import annotations

import asyncio

import numpy as np
from livekit import rtc

from ..trace import Trace
from ..tracks import TONE_HZ

SR = 48000
WINDOW_MS = 20
HOLD_MS = 40            # a tone counts as heard if seen within the last 40 ms (smooths jitter)
DETECT_THRESHOLD = 0.05  # amplitude, fraction of full scale (tones are 0.3)
HZ_TO_NAME = {v: k for k, v in TONE_HZ.items()}

_NFFT = SR // 5          # zero-pad to 5 Hz bins
_FREQS = np.fft.rfftfreq(_NFFT, 1.0 / SR)
_BANDS = {f: (_FREQS > f - 20) & (_FREQS < f + 20) for f in TONE_HZ.values()}


def detect_tones(samples: np.ndarray) -> list[float]:
    x = samples.astype(np.float64) / 32768.0
    w = np.hanning(len(x))
    spec = np.abs(np.fft.rfft(x * w, n=_NFFT)) * 2.0 / w.sum()
    return [f for f, band in _BANDS.items() if spec[band].max() > DETECT_THRESHOLD]


class Probe:
    def __init__(self, role: str, trace: Trace, call_id: str):
        self.role, self.trace, self.call_id = role, trace, call_id
        self.last_seen: dict[float, float] = {}
        self._tasks: set[asyncio.Task] = set()
        self._sampler: asyncio.Task | None = None

    def attach(self, room: rtc.Room):
        @room.on("track_subscribed")
        def _on_sub(track, pub, participant):
            self.trace.emit("sub_event", call_id=self.call_id, listener=self.role, ev="subscribed",
                            src=participant.identity, track=pub.name, sid=pub.sid)
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                t = asyncio.create_task(self._read(track, pub.sid, pub.name))
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)

        @room.on("track_unsubscribed")
        def _on_unsub(track, pub, participant):
            self.trace.emit("sub_event", call_id=self.call_id, listener=self.role, ev="unsubscribed",
                            src=participant.identity, track=pub.name, sid=pub.sid)

        if self._sampler is None:
            self._sampler = asyncio.create_task(self._sample())

    async def _read(self, track, sid: str, name: str):
        stream = rtc.AudioStream(track, sample_rate=SR, num_channels=1, frame_size_ms=WINDOW_MS)
        start, frames = self.trace.now_ms(), 0
        try:
            async for ev in stream:
                frames += 1
                now = self.trace.now_ms()
                for f in detect_tones(np.frombuffer(ev.frame.data, dtype=np.int16)):
                    self.last_seen[f] = now
        except asyncio.CancelledError:
            pass
        finally:
            dur = self.trace.now_ms() - start
            self.trace.emit("stream_stats", call_id=self.call_id, listener=self.role, sid=sid, track=name,
                            frames=frames, dur_ms=round(dur, 1),
                            expected_frames=round(dur / WINDOW_MS))
            await stream.aclose()

    async def _sample(self):
        try:
            while True:
                await asyncio.sleep(WINDOW_MS / 1000)
                now = self.trace.now_ms()
                hears = sorted(HZ_TO_NAME[f] for f, t in self.last_seen.items() if now - t <= HOLD_MS)
                self.trace.emit("probe", call_id=self.call_id, listener=self.role, hears=hears)
        except asyncio.CancelledError:
            pass

    def hears_now(self) -> set[str]:
        now = self.trace.now_ms()
        return {HZ_TO_NAME[f] for f, t in self.last_seen.items() if now - t <= HOLD_MS}

    async def close(self):
        if self._sampler:
            self._sampler.cancel()
            self._sampler = None
        for t in list(self._tasks):
            t.cancel()
