"""
gateway/metrics.py
------------------
In-memory token-savings counters for GET /metrics.

  * TRIM: every trimmed tool result reports raw vs trimmed tokens through the
    trimmer's metric hook.
  * CODE: for each /run_code run, the raw tool results that stayed inside the
    sandbox vs what the script returned and printed (the only part the model
    reads).

Counts are tokens of the serialized data (see trimming.metrics.count_tokens),
not billed tokens. They reset when the gateway restarts.
"""

from __future__ import annotations

import threading
from typing import Any

from trimming.metrics import encoding_name


class TokenMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._trim = {"calls": 0, "raw_tokens": 0, "returned_tokens": 0}
        self._code = {"runs": 0, "raw_tokens": 0, "returned_tokens": 0}

    def record_trim(self, metric: dict[str, Any]) -> None:
        """Hook for trimming.metrics.add_metric_hook."""
        with self._lock:
            self._trim["calls"] += 1
            self._trim["raw_tokens"] += int(metric.get("before_tokens", 0))
            self._trim["returned_tokens"] += int(metric.get("after_tokens", 0))

    def record_code(self, raw_tokens: int, returned_tokens: int) -> None:
        with self._lock:
            self._code["runs"] += 1
            self._code["raw_tokens"] += raw_tokens
            self._code["returned_tokens"] += returned_tokens

    def reset(self) -> None:
        with self._lock:
            for bucket in (self._trim, self._code):
                for key in bucket:
                    bucket[key] = 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            trim, code = dict(self._trim), dict(self._code)
        for bucket in (trim, code):
            bucket["saved_tokens"] = max(0, bucket["raw_tokens"] - bucket["returned_tokens"])
            bucket["saved_pct"] = (
                round(100 * bucket["saved_tokens"] / bucket["raw_tokens"], 1)
                if bucket["raw_tokens"] else 0.0
            )
        raw = trim["raw_tokens"] + code["raw_tokens"]
        returned = trim["returned_tokens"] + code["returned_tokens"]
        return {
            "tokenizer": encoding_name(),
            "trim": trim,
            "code": code,
            "total": {
                "raw_tokens": raw,
                "returned_tokens": returned,
                "saved_tokens": max(0, raw - returned),
                "saved_pct": round(100 * (raw - returned) / raw, 1) if raw else 0.0,
            },
        }
