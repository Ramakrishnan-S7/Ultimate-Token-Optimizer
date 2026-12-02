"""TTL and size-limited storage for full trimmed results."""

from __future__ import annotations

import copy
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class ResultStore:
    def __init__(
        self,
        ttl_seconds: int = 3600,
        max_entries: int = 1000,
        sqlite_path: str | Path | None = None,
        max_result_bytes: int = 10 * 1024 * 1024,
    ):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.max_result_bytes = max_result_bytes
        self._memory: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.RLock()
        self._connection = None
        if sqlite_path:
            path = Path(sqlite_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(str(path), check_same_thread=False)
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS results (
                    result_id TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            self._connection.commit()

    def put(self, result_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            now = time.time()
            self._purge_expired(now)
            while len(self._memory) >= self.max_entries:
                oldest = min(self._memory, key=lambda key: self._memory[key][0])
                del self._memory[oldest]

            import json
            payload_text = json.dumps(payload, ensure_ascii=False)
            if len(payload_text.encode("utf-8")) > self.max_result_bytes:
                raise ValueError("Result exceeds configured size cap")

            expires_at = now + self.ttl_seconds
            self._memory[result_id] = (expires_at, copy.deepcopy(payload))
            if self._connection is not None:
                self._connection.execute(
                    "INSERT OR REPLACE INTO results VALUES (?, ?, ?)",
                    (result_id, expires_at, payload_text),
                )
                self._connection.commit()

    def get(self, result_id: str) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            self._purge_expired(now)
            record = self._memory.get(result_id)
            if record is not None:
                return copy.deepcopy(record[1])
            if self._connection is not None:
                row = self._connection.execute(
                    "SELECT payload, expires_at FROM results WHERE result_id = ?",
                    (result_id,),
                ).fetchone()
                if row is not None and row[1] > now:
                    import json
                    payload = json.loads(row[0])
                    self._memory[result_id] = (row[1], copy.deepcopy(payload))
                    return payload
                if row is not None:
                    self._connection.execute(
                        "DELETE FROM results WHERE result_id = ?",
                        (result_id,),
                    )
                    self._connection.commit()
            raise KeyError("Unknown or expired result_id")

    def _purge_expired(self, now: float) -> None:
        expired = [
            result_id
            for result_id, (expires_at, _) in self._memory.items()
            if expires_at <= now
        ]
        for result_id in expired:
            del self._memory[result_id]
        if self._connection is not None:
            self._connection.execute(
                "DELETE FROM results WHERE expires_at <= ?",
                (now,),
            )
            self._connection.commit()


_default_store = ResultStore()


def expand(
    result_id: str,
    fields: list[str] | None = None,
    page: int = 1,
    store: ResultStore | None = None,
) -> dict[str, Any]:
    """Retrieve full or selected stored data with one-based pagination."""
    if page < 1:
        raise ValueError("page must be greater than or equal to 1")
    selected_store = store or _default_store
    payload = selected_store.get(result_id)
    data = payload

    if fields:
        data = {field: payload[field] for field in fields if field in payload}

    if isinstance(data, dict):
        for key, value in list(data.items()):
            if isinstance(value, list):
                page_size = 20
                start = (page - 1) * page_size
                data[key] = value[start:start + page_size]
                data[f"{key}_page"] = page
                data[f"{key}_page_size"] = page_size
    elif isinstance(data, list):
        page_size = 20
        start = (page - 1) * page_size
        data = {
            "items": data[start:start + page_size],
            "page": page,
            "page_size": page_size,
        }

    return data
