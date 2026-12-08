"""Publish a continuous sine tone as a named audio track."""

from __future__ import annotations

import asyncio

import numpy as np
from livekit import rtc

SR = 48000
AMP = 0.3  # fraction of full scale


class Tone:
    def __init__(self, room: rtc.Room, name: str, freq: float | None):
        """freq=None publishes silence (used by the 'silent' human)."""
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
        n = SR // 100  # 10 ms frames
        step = 2 * np.pi * (self.freq or 0.0) / SR
        try:
            while True:
                if self.freq:
                    ph = self._phase + step * np.arange(n)
                    self._phase = float((self._phase + step * n) % (2 * np.pi))
                    samples = (AMP * 32767 * np.sin(ph)).astype(np.int16)
                else:
                    samples = np.zeros(n, dtype=np.int16)
                await self.source.capture_frame(rtc.AudioFrame(samples.tobytes(), SR, 1, n))
        except asyncio.CancelledError:
            pass

    async def stop(self):
        if self._task:
            self._task.cancel()
            self._task = None
