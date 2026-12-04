"""
audit/logger.py
---------------
Append-only structured audit log.

Each event is a JSON line written to audit/audit.log.
An in-memory ring buffer supports the /audit/recent endpoint.

Schema (every event):
  ts            ISO-8601 UTC timestamp
  event         operation name (find_tools | call_tool | run_code | route_task)
  request_id    UUID of the request
  **kwargs      operation-specific fields (server_id, tool_name, latency_ms, …)
"""

from __future__ import annotations

import json
import os
import os
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG_PATH    = Path(os.getenv("AUDIT_LOG_PATH", "audit/audit.log"))
BUFFER_SIZE = 1000   # entries kept in memory


class AuditLogger:
    def __init__(self):
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self._lock   = threading.Lock()
        self._buffer: deque[dict] = deque(maxlen=BUFFER_SIZE)

    def log(self, event: str, **kwargs: Any):
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **kwargs,
        }
        line = json.dumps(entry, default=str)

        with self._lock:
            self._buffer.append(entry)
            with open(LOG_PATH, "a") as f:
                f.write(line + "\n")

        # Also print to stdout in development
        print(f"[audit] {entry['ts']} {event}"
              f"  rid={kwargs.get('request_id','?')}"
              f"  lat={kwargs.get('latency_ms','?')}ms"
              f"  status={kwargs.get('status','?')}")

    def recent(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._buffer)[-limit:]

    def stats(self) -> dict:
        """Aggregate success rates and avg latency by event type."""
        with self._lock:
            entries = list(self._buffer)

        counts: dict[str, int]   = {}
        with_status: dict[str, int] = {}
        success: dict[str, int]  = {}
        latency: dict[str, list] = {}

        for e in entries:
            ev = e["event"]
            counts[ev]  = counts.get(ev, 0) + 1
            if "status" in e:
                with_status[ev] = with_status.get(ev, 0) + 1
            if e.get("status") == "success":
                success[ev] = success.get(ev, 0) + 1
            if "latency_ms" in e:
                latency.setdefault(ev, []).append(e["latency_ms"])

        result = {}
        for ev, cnt in counts.items():
            lats = latency.get(ev, [])
            result[ev] = {
                "count": cnt,
                # None for events that carry no status (e.g. plan_task)
                "success_rate": (round(success.get(ev, 0) / with_status[ev], 3)
                                 if with_status.get(ev) else None),
                "avg_latency_ms": round(sum(lats) / len(lats), 1) if lats else None,
            }
        return result
