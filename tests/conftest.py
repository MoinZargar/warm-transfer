import json
import socket

import pytest


def _up(port: int) -> bool:
    try:
        with socket.create_connection(("localhost", port), timeout=1):
            return True
    except OSError:
        return False


def pytest_collection_modifyitems(config, items):
    if _up(7880) and _up(5432):
        return
    skip = pytest.mark.skip(reason="LiveKit (7880) / Postgres (5432) not running: docker compose up -d")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


def dump(summary: dict) -> str:
    return json.dumps(summary, indent=2, default=str)
