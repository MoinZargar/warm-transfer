"""Caller bot: publishes ravi-voice (300 Hz), auto-subscribe ON like a real client, probes what it hears."""

from __future__ import annotations

from ..trace import Trace
from ..tracks import Identities
from .base import ToneBot


class RaviBot(ToneBot):
    def __init__(self, room_name: str, ids: Identities, trace: Trace, call_id: str):
        super().__init__("ravi", "ravi-voice", room_name, ids, trace, call_id, auto_subscribe=True)
