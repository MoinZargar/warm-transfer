"""In-memory asyncio timers, each stamped with the call version it was set at.

When a timer fires, the controller compares set_at_version with the current version:
a ring timer set at v3 that fires after the human answered (v4) is ignored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


class Timers:
    def __init__(self, fire: Callable[[str, int], Awaitable[None]]):
        self._fire = fire
        self._tasks: dict[str, asyncio.Task] = {}

    def set(self, kind: str, delay_s: float, set_at_version: int):
        self.cancel(kind)

        async def run():
            await asyncio.sleep(delay_s)
            self._tasks.pop(kind, None)
            await self._fire(kind, set_at_version)

        self._tasks[kind] = asyncio.create_task(run())

    def cancel(self, kind: str):
        t = self._tasks.pop(kind, None)
        if t:
            t.cancel()

    def cancel_all(self):
        for k in list(self._tasks):
            self.cancel(k)

    def active(self) -> set[str]:
        return set(self._tasks)
