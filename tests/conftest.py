import json
import socket
from urllib.parse import urlparse

import pytest

from wt.config import settings


def _up(url: str, default_port: int) -> bool:
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname or "localhost", u.port or default_port), timeout=1):
            return True
    except OSError:
        return False


def pytest_collection_modifyitems(config, items):
    if _up(settings.livekit_url, 7880) and _up(settings.database_url, 5432):
        return
    skip = pytest.mark.skip(reason="LiveKit (7880) / Postgres (5432) not running: docker compose up -d")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


def dump(summary: dict) -> str:
    return json.dumps(summary, indent=2, default=str)
