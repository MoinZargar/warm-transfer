"""One call under test: Postgres + LiveKit + Aria (controller) + Ravi bot + BotDialer/Priya bot."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path

from livekit import api

from .agent.aria import Aria
from .bots.priya import PriyaScript
from .bots.ravi import RaviBot
from .config import Settings, settings as default_settings
from .controller import FailHook
from .db import Db
from .dialer import BotDialer
from .phases import Phase
from .trace import Trace
from .tracks import Identities

ROOT = Path(__file__).resolve().parents[2]


class Harness:
    def __init__(self, *, name: str = "call", script: PriyaScript = PriyaScript(), cfg: Settings = default_settings,
                 lock_enabled: bool | None = None, fail_hook: FailHook | None = None, trace_dir: Path | None = None):
        self.call_id = f"{name}-{uuid.uuid4().hex[:8]}"
        self.script, self.cfg, self.lock_enabled, self.fail_hook = script, cfg, lock_enabled, fail_hook
        self.trace_dir = trace_dir or ROOT / "traces"
        self.ids = Identities()

    async def __aenter__(self) -> "Harness":
        self.trace = Trace(self.trace_dir / f"{self.call_id}.jsonl")
        self.db = await Db.connect(self.cfg.database_url)
        await self.db.migrate()
        self.lk = api.LiveKitAPI(self.cfg.http_url, self.cfg.api_key, self.cfg.api_secret)
        self.dialer = BotDialer(self.lk, self.ids, self.trace, self.script)
        self.aria = Aria(call_id=self.call_id, room_name=self.call_id, ids=self.ids, db=self.db, lk=self.lk,
                         trace=self.trace, dialer=self.dialer, cfg=self.cfg, lock_enabled=self.lock_enabled,
                         fail_hook=self.fail_hook)
        self.ravi = RaviBot(self.call_id, self.ids, self.trace, self.call_id)
        return self

    async def start(self):
        await self.aria.start()
        await self.ravi.join()

    def mark_reset(self, kind: str):
        """Trace marker for an injected reset; exposure right after it is graded as reset_tail."""
        self.trace.emit("reset", call_id=self.call_id, reset=kind)

    async def phase(self) -> Phase:
        return (await self.db.get_call(self.call_id)).phase

    async def wait_phase(self, *phases: Phase, timeout: float = 15.0) -> Phase:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            p = await self.phase()
            if p in phases:
                return p
            await asyncio.sleep(0.05)
        raise TimeoutError(f"phase {await self.phase()} not in {phases} after {timeout}s")

    async def wait_hears(self, role: str, names: set[str], timeout: float = 10.0, stable_ms: float = 300) -> None:
        probe = {"ravi": self.ravi.probe, "aria": self.aria.probe}.get(role) or self.dialer.bot.probe
        end = time.monotonic() + timeout
        since = None
        while time.monotonic() < end:
            if probe.hears_now() == names:
                since = since or time.monotonic()
                if (time.monotonic() - since) * 1000 >= stable_ms:
                    return
            else:
                since = None
            await asyncio.sleep(0.02)
        raise TimeoutError(f"{role} hears {sorted(probe.hears_now())}, wanted {sorted(names)}")

    async def __aexit__(self, *exc):
        for step in (self.aria.stop, self.ravi.close, self.dialer.close):
            try:
                await step()
            except Exception:
                pass
        try:
            await self.lk.room.delete_room(api.DeleteRoomRequest(room=self.call_id))
        except Exception:
            pass
        await self.lk.aclose()
        await self.db.close()
        self.trace.close()
