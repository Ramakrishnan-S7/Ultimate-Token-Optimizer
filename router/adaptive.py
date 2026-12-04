"""
router/adaptive.py
------------------
AdaptiveRouter — runs one tool call on one of two paths:
  • "direct"  – direct MCP tool call, followed by gateway result trimming (TRIM)
  • "code"    – Code Mode sandbox, the raw result stays in the sandbox (CODE)

The path is chosen by the rule-based `decide_route` (router/choose_route.py)
from the tool's tags and the task text. Risky calls (writes, external data,
high risk level) always go direct. If Code Mode fails, the call falls back to
the direct path. Rolling success rates and latencies are kept per path for
/metrics. Low-risk direct results are cached briefly.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import deque
from typing import Any

from router.code_runner import CodeRunner
from router.choose_route import decide_route
from retrieval.tool_specs import load_tool_specs


HISTORY_WINDOW = 500      # rolling window for success-rate stats
CACHE_TTL = 60            # seconds tool-result cache entries live


class RollingStats:
    """Maintains a sliding window of (success, latency_ms) outcomes."""

    def __init__(self, window: int = HISTORY_WINDOW):
        self._buf: deque[tuple[bool, float]] = deque(maxlen=window)

    def record(self, success: bool, latency_ms: float):
        self._buf.append((success, latency_ms))

    @property
    def calls(self) -> int:
        return len(self._buf)

    @property
    def success_rate(self) -> float:
        if not self._buf:
            return 1.0
        return sum(1 for s, _ in self._buf if s) / len(self._buf)

    @property
    def avg_latency(self) -> float:
        lats = [l for _, l in self._buf if l > 0]
        return sum(lats) / len(lats) if lats else 100.0


class AdaptiveRouter:
    def __init__(self, pool, runner: CodeRunner, audit):
        self.pool    = pool
        self.runner  = runner
        self.audit   = audit

        self._stats: dict[str, RollingStats] = {
            "direct": RollingStats(),
            "code":   RollingStats(),
        }
        # Simple cache: sha256(server+tool+args) → {result, expires}
        self._cache: dict[str, dict] = {}

    # ── Public API ─────────────────────────────────────────────────────────

    async def route(
        self,
        task_id: str,
        description: str,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        risk_level: str = "low",
    ) -> dict:
        """
        Decide mode, execute, return result + routing metadata.
        """
        # 1. Check cache
        cache_key = _cache_key(server_id, tool_name, arguments)
        cached = self._cache.get(cache_key)
        if risk_level == "low" and cached and cached["expires"] > time.time():
            return {
                "mode": "trim",
                "execution_mode": "cache",
                "result": cached["result"],
                "requires_approval": False,
            }

        # 2. Decide: rule-based TRIM vs CODE from the tool's tags.
        decision = decide_route(
            description,
            [self._tool_spec(server_id, tool_name)],
            risk_level=risk_level,
        )
        execution_mode = "code" if decision.route == "CODE" else "direct"

        requires_approval = risk_level == "high"

        # 3. Execute
        t0 = time.monotonic()
        fallback_from = None
        code_error = None
        if execution_mode == "code":
            code = _build_tool_code(server_id, tool_name, arguments)
            try:
                outcome = await self.runner.execute(
                    code,
                    context={
                        "server_id": server_id,
                        "tool_name": tool_name,
                        "arguments": arguments,
                    },
                    task_id=task_id,
                    risk_level=risk_level,
                )
            except Exception as exc:  # noqa: BLE001
                outcome = {"ok": False, "error": str(exc), "code_failed": True}

            code_failed = bool(outcome.get("code_failed", bool(outcome.get("error"))))
            code_latency = (time.monotonic() - t0) * 1000
            if code_failed:
                # Fallback signal: code failed or timed out → run step by step
                # on the direct (TRIM) path instead.
                self._stats["code"].record(False, code_latency)
                fallback_from = "code"
                code_error = outcome.get("error")
                execution_mode = "direct"
                t0 = time.monotonic()
            else:
                result = outcome.get("result")
                self.record_outcome(task_id, "code", success=True,
                                    latency_ms=code_latency)

        if execution_mode == "direct":
            try:
                result = await self.pool.call_tool(server_id, tool_name, arguments)
            except Exception:
                self.record_outcome(task_id, "direct", success=False,
                                    latency_ms=(time.monotonic() - t0) * 1000)
                raise
            latency_ms = (time.monotonic() - t0) * 1000
            self.record_outcome(task_id, "direct", success=True,
                                latency_ms=latency_ms)

        # 4. Cache safe/idempotent results
        if risk_level == "low" and execution_mode == "direct":
            self._cache[cache_key] = {
                "result": result,
                "expires": time.time() + CACHE_TTL,
            }

        return {
            "mode": "trim" if execution_mode == "direct" else "code",
            "execution_mode": execution_mode,
            "result": result,
            "requires_approval": requires_approval,
            "fallback_from": fallback_from,
            "code_error": code_error,
            "route_reason": (
                "code failed; fell back to a direct call"
                if fallback_from else decision.reason
            ),
        }

    def _tool_spec(self, server_id: str, tool_name: str):
        """ToolSpec (with returns/effect/source tags) for one tool."""
        raw = {"name": tool_name, "server_id": server_id}
        servers = getattr(self.pool, "servers", None)
        server = servers.get(server_id) if isinstance(servers, dict) else None
        if server is not None:
            for tool in getattr(server, "_tools_cache", []) or []:
                if isinstance(tool, dict) and tool.get("name") == tool_name:
                    raw = {**tool, "server_id": server_id}
                    break
        return load_tool_specs([raw])[0]

    def record_outcome(
        self,
        task_id: str,
        mode: str,
        success: bool,
        latency_ms: float,
    ):
        """Called by gateway endpoints after execution completes."""
        self._stats[mode].record(success, latency_ms)

    def stats(self) -> dict[str, dict[str, float | int]]:
        """Rolling success rate and latency per path (for /metrics)."""
        return {
            mode: {"calls": st.calls, "success_rate": round(st.success_rate, 3),
                   "avg_latency_ms": round(st.avg_latency, 2)}
            for mode, st in self._stats.items()
        }


# ── Helpers ───────────────────────────────────────────────────────────────────

def _cache_key(server_id: str, tool_name: str, arguments: dict) -> str:
    blob = json.dumps({"s": server_id, "t": tool_name, "a": arguments},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _build_tool_code(server_id: str, tool_name: str, arguments: dict) -> str:
    """Generate a Code Mode (TypeScript) script that calls one tool via the bridge."""
    name = json.dumps(f"{server_id}__{tool_name}")
    return f"return await tools.call({name}, {json.dumps(arguments)});"
