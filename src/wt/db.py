"""asyncpg pool and the few queries the controller needs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import asyncpg

from .phases import Phase

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


@dataclass(frozen=True)
class Call:
    call_id: str
    room: str
    phase: Phase
    version: int
    human_id: str | None


class Db:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "Db":
        return cls(await asyncpg.create_pool(dsn, min_size=1, max_size=10))

    async def close(self):
        await self.pool.close()

    async def migrate(self):
        async with self.pool.acquire() as c:
            for f in sorted(MIGRATIONS.glob("*.sql")):
                await c.execute(f.read_text())

    async def create_call(self, call_id: str, room: str) -> Call:
        row = await self.pool.fetchrow(
            "INSERT INTO calls(call_id, room, phase) VALUES ($1, $2, $3) RETURNING *",
            call_id, room, Phase.TALKING.value,
        )
        return _call(row)

    async def get_call(self, call_id: str) -> Call | None:
        row = await self.pool.fetchrow("SELECT * FROM calls WHERE call_id=$1", call_id)
        return _call(row) if row else None

    async def get_version(self, call_id: str) -> int | None:
        return await self.pool.fetchval("SELECT version FROM calls WHERE call_id=$1", call_id)

    async def transition(
        self, call_id: str, read_version: int, from_phase: Phase, to_phase: Phase, event: str,
        human_id: str | None = None,
    ) -> int | None:
        """Conditional phase change + audit row in one transaction. Returns the new version,
        or None if the version moved on (stale: caller must re-read and re-decide)."""
        async with self.pool.acquire() as c, c.transaction():
            new_version = await c.fetchval(
                """UPDATE calls SET phase=$1, version=version+1, updated_at=now(),
                       human_id=COALESCE($4, human_id)
                   WHERE call_id=$2 AND version=$3 RETURNING version""",
                to_phase.value, call_id, read_version, human_id,
            )
            if new_version is None:
                return None
            await c.execute(
                "INSERT INTO transitions(call_id, from_phase, to_phase, version, event) VALUES ($1,$2,$3,$4,$5)",
                call_id, from_phase.value, to_phase.value, new_version, event,
            )
            return new_version

    async def transitions(self, call_id: str) -> list[dict]:
        rows = await self.pool.fetch("SELECT * FROM transitions WHERE call_id=$1 ORDER BY id", call_id)
        return [dict(r) for r in rows]


def _call(row) -> Call:
    return Call(row["call_id"], row["room"], Phase(row["phase"]), row["version"], row["human_id"])
