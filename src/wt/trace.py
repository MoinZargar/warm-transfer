"""JSON-lines trace. Tests and reports are computed only from traces.

All components of one run share one process clock (t_ms since the trace was opened),
so probe records and controller records are directly comparable.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class Trace:
    def __init__(self, path: Path | None = None):
        self.t0 = time.monotonic()
        self.records: list[dict] = []
        self.path = path
        self._fh = None
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = path.open("w", encoding="utf-8")

    def now_ms(self) -> float:
        return (time.monotonic() - self.t0) * 1000.0

    def emit(self, kind: str, **fields: Any) -> dict:
        rec = {"t_ms": round(self.now_ms(), 2), "kind": kind, **fields}
        self.records.append(rec)
        if self._fh:
            self._fh.write(json.dumps(rec, default=str) + "\n")
        return rec

    def flush(self):
        if self._fh:
            self._fh.flush()

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None

    def of(self, kind: str, **match: Any) -> list[dict]:
        return [r for r in self.records if r["kind"] == kind and all(r.get(k) == v for k, v in match.items())]
