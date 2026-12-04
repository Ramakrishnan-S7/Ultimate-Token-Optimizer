"""
router/adaptive.py
------------------
AdaptiveRouter — predicts whether a task should be executed via:
  • "direct"  – direct MCP tool call, followed by gateway result trimming
  • "code"    – code-mode sandbox (flexible chaining, handles large/complex results)

Decision is made by a LogisticRegression model trained on task features.
Falls back to a heuristic rule set when the model has fewer than MIN_SAMPLES
training examples.

Feature vector (8 dims):
  0  estimated_tool_calls     – how many tool calls the task likely needs
  1  result_size_score        – expected output size (0=small, 1=large)
  2  chaining_needed          – whether results feed each other
  3  risk_score               – 0=low, 0.5=medium, 1.0=high
  4  cache_hit_prob           – estimated cache-hit probability
  5  direct_success_rate      – rolling success rate for direct calls
  6  code_success_rate        – rolling success rate for code-mode calls
  7  direct_avg_latency_norm  – normalised mean latency for direct (0-1)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections import deque
from typing import Any

import numpy as np

from router.feature_extractor import FeatureExtractor
from router.code_runner import CodeRunner
from router.choose_route import decide_route
from retrieval.tool_specs import load_tool_specs


MIN_SAMPLES = 20          # train model only after this many observations
HISTORY_WINDOW = 500      # rolling window for success-rate stats
CACHE_TTL = 60            # seconds tool-result cache entries live


class RollingStats:
    """Maintains a sliding window of (success, latency_ms) outcomes."""

    def __init__(self, window: int = HISTORY_WINDOW):
        self._buf: deque[tuple[bool, float]] = deque(maxlen=window)

    def record(self, success: bool, latency_ms: float):
        self._buf.append((success, latency_ms))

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

        self._extractor = FeatureExtractor()
        self._stats: dict[str, RollingStats] = {
            "direct": RollingStats(),
            "code":   RollingStats(),
        }
        # Simple cache: sha256(server+tool+args) → {result, expires}
        self._cache: dict[str, dict] = {}
        # Training buffer: list of (feature_vec, label)  label=0 direct, 1 code
        self._training_data: list[tuple[list[float], int]] = []
        # Lazy-loaded sklearn model
        self._model = None
        # Map task_id → feature vec for outcome recording
        self._pending_features: dict[str, list[float]] = {}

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
                "features": cached["features"],
                "requires_approval": False,
            }

        # 2. Extract features
        features = self._extractor.extract(
            description=description,
            tool_name=tool_name,
            arguments=arguments,
            risk_level=risk_level,
            direct_success_rate=self._stats["direct"].success_rate,
            code_success_rate=self._stats["code"].success_rate,
            direct_avg_latency=self._stats["direct"].avg_latency,
        )
        self._pending_features[task_id] = features

        # 3. Decide: rule-based TRIM vs CODE from the tool's tags.
        #    (The learned model below is kept for analysis only.)
        decision = decide_route(
            description,
            [self._tool_spec(server_id, tool_name)],
            risk_level=risk_level,
        )
        execution_mode = "code" if decision.route == "CODE" else "direct"

        requires_approval = risk_level == "high"

        # 4. Execute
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

        # 5. Cache safe/idempotent results
        if risk_level == "low" and execution_mode == "direct":
            self._cache[cache_key] = {
                "result": result,
                "features": features,
                "expires": time.time() + CACHE_TTL,
            }

        return {
            "mode": "trim" if execution_mode == "direct" else "code",
            "execution_mode": execution_mode,
            "result": result,
            "features": features,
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

        features = self._pending_features.pop(task_id, None)
        if features is not None:
            label = 0 if mode == "direct" else 1
            # Only add to training set if the outcome was positive
            if success:
                self._training_data.append((features, label))
                self._maybe_retrain()

    # ── Decision logic ─────────────────────────────────────────────────────

    def _decide(self, features: list[float], risk_level: str) -> str:
        """
        Return "direct" or "code".

        Priority order:
          1. Safety: high-risk → direct (preserve audit trail)
          2. Simple single-step task → direct, then trim the result
          3. ML model for complex tasks (once trained)
          4. Heuristic fallback for complex tasks
        """
        # Safety-aware override
        if risk_level == "high":
            return "direct"

        if features[2] <= 0.5 and features[0] <= 3:
            return "direct"

        # ML model
        if self._model is not None:
            X = np.array(features, dtype=float).reshape(1, -1)
            prob_code = self._model.predict_proba(X)[0][1]
            return "code" if prob_code > 0.55 else "direct"

        # Heuristic fallback
        return self._heuristic(features)

    @staticmethod
    def _heuristic(f: list[float]) -> str:
        """
        Rule-based fallback when training data is insufficient.

        f[0] = estimated_tool_calls
        f[1] = result_size_score
        f[2] = chaining_needed
        f[3] = risk_score
        """
        if f[2] > 0.5:            # chaining needed → code handles it better
            return "code"
        if f[0] > 3:              # many tool calls → code batches them
            return "code"
        return "direct"

    def _maybe_retrain(self):
        if len(self._training_data) < MIN_SAMPLES:
            return
        if len(self._training_data) % 10 != 0:  # retrain every 10 new samples
            return
        try:
            from sklearn.linear_model import LogisticRegression
            X = np.array([f for f, _ in self._training_data])
            y = np.array([l for _, l in self._training_data])
            model = LogisticRegression(max_iter=200, C=1.0)
            model.fit(X, y)
            self._model = model
            print(f"[router] model retrained on {len(self._training_data)} samples")
        except ImportError:
            pass   # sklearn not available; stay on heuristic


# ── Helpers ───────────────────────────────────────────────────────────────────

def _cache_key(server_id: str, tool_name: str, arguments: dict) -> str:
    blob = json.dumps({"s": server_id, "t": tool_name, "a": arguments},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _build_tool_code(server_id: str, tool_name: str, arguments: dict) -> str:
    """Generate a Code Mode (TypeScript) script that calls one tool via the bridge."""
    name = json.dumps(f"{server_id}__{tool_name}")
    return f"return await tools.call({name}, {json.dumps(arguments)});"
