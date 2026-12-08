"""Settings from the environment (.env is loaded if present)."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    livekit_url: str = os.environ.get("LIVEKIT_URL", "ws://localhost:7880")
    api_key: str = os.environ.get("LIVEKIT_API_KEY", "devkey")
    api_secret: str = os.environ.get("LIVEKIT_API_SECRET", "secret")
    database_url: str = os.environ.get("DATABASE_URL", "postgresql://wt:wt@localhost:5432/wt")
    reconcile_lock: bool = os.environ.get("RECONCILE_LOCK", "1") != "0"
    fast_path: bool = os.environ.get("FAST_PATH", "1") != "0"   # privacy fast path on new track / participant
    ring_timeout_s: float = _f("RING_TIMEOUT_S", 20.0)
    briefing_deadline_s: float = _f("BRIEFING_DEADLINE_S", 15.0)
    caller_grace_s: float = _f("CALLER_GRACE_S", 3.0)        # wait before treating a caller drop as caller_left
    periodic_reconcile_s: float = _f("PERIODIC_RECONCILE_S", 5.0)

    @property
    def http_url(self) -> str:
        return self.livekit_url.replace("ws://", "http://").replace("wss://", "https://")


settings = Settings()
