"""
router/tradeoff_model.py
------------------------
Cost–Latency–Accuracy trade-off model.

Builds an empirical crossover surface from observed execution data:
  For each (feature_bucket, mode) pair we track:
    - cost_usd    (token cost + infra estimate)
    - latency_ms
    - accuracy    (success rate proxy)

Provides:
  crossover_point(features) → dict  with the mode that wins on each axis
  pareto_mode(features, weights) → str  weighted Pareto-optimal mode

Used by AdaptiveRouter as an optional override when enough data is available.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import NamedTuple

# ─── Token cost assumptions (adjust to current pricing) ─────────────────────
COST_PER_1K_INPUT_TOKENS  = 0.003   # USD  (GPT-4o-mini scale)
COST_PER_1K_OUTPUT_TOKENS = 0.012
INFRA_COST_PER_CODE_EXEC  = 0.0002  # fixed overhead per sandbox run


class ObservationKey(NamedTuple):
    """Coarse bucket of feature space for aggregation."""
    tool_calls_bucket: int    # 1 | 2-3 | 4+
    result_large: bool
    chaining: bool
    risk: str                 # low | medium | high


@dataclass
class ModeStats:
    n: int = 0
    total_cost: float = 0.0
    total_latency: float = 0.0
    total_success: int = 0

    @property
    def avg_cost(self) -> float:
        return self.total_cost / self.n if self.n else math.inf

    @property
    def avg_latency(self) -> float:
        return self.total_latency / self.n if self.n else math.inf

    @property
    def accuracy(self) -> float:
        return self.total_success / self.n if self.n else 0.0


class TradeoffModel:
    def __init__(self):
        # (key, mode) → ModeStats
        self._stats: dict[tuple, ModeStats] = defaultdict(ModeStats)

    # ── Data ingestion ─────────────────────────────────────────────────────

    def record(
        self,
        features: list[float],
        mode: str,
        success: bool,
        latency_ms: float,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ):
        key = self._bucket(features)
        cost = _estimate_cost(mode, tokens_in, tokens_out)

        s = self._stats[(key, mode)]
        s.n              += 1
        s.total_cost     += cost
        s.total_latency  += latency_ms
        s.total_success  += int(success)

    # ── Query ──────────────────────────────────────────────────────────────

    def crossover_point(self, features: list[float]) -> dict:
        """
        Return which mode wins on each axis (cost / latency / accuracy)
        for the given feature vector.
        """
        key = self._bucket(features)
        direct = self._stats.get((key, "direct"), ModeStats())
        code   = self._stats.get((key, "code"),   ModeStats())

        def winner(d_val, c_val, lower_is_better: bool) -> str:
            if d_val == math.inf and c_val == math.inf:
                return "unknown"
            if lower_is_better:
                return "direct" if d_val <= c_val else "code"
            return "direct" if d_val >= c_val else "code"

        return {
            "cost_winner":     winner(direct.avg_cost, code.avg_cost, True),
            "latency_winner":  winner(direct.avg_latency, code.avg_latency, True),
            "accuracy_winner": winner(direct.accuracy, code.accuracy, False),
            "direct_stats": {
                "avg_cost_usd": round(direct.avg_cost, 6),
                "avg_latency_ms": round(direct.avg_latency, 1),
                "accuracy": round(direct.accuracy, 3),
                "n": direct.n,
            },
            "code_stats": {
                "avg_cost_usd": round(code.avg_cost, 6),
                "avg_latency_ms": round(code.avg_latency, 1),
                "accuracy": round(code.accuracy, 3),
                "n": code.n,
            },
        }

    def pareto_mode(
        self,
        features: list[float],
        weights: dict[str, float] | None = None,
    ) -> str:
        """
        Return the mode with the best weighted score across cost/latency/accuracy.

        Default weights: accuracy=0.5, cost=0.3, latency=0.2
        """
        w = weights or {"accuracy": 0.5, "cost": 0.3, "latency": 0.2}
        key = self._bucket(features)

        scores: dict[str, float] = {}
        for mode in ("direct", "code"):
            st = self._stats.get((key, mode), ModeStats())
            if st.n == 0:
                scores[mode] = -math.inf
                continue
            # Normalise: higher is better for all three dimensions
            cost_score    = 1.0 / (1.0 + st.avg_cost * 1000)
            latency_score = 1.0 / (1.0 + st.avg_latency / 1000)
            acc_score     = st.accuracy
            scores[mode] = (
                w["accuracy"] * acc_score
                + w["cost"]    * cost_score
                + w["latency"] * latency_score
            )

        return max(scores, key=lambda m: scores[m])

    # ── Helpers ────────────────────────────────────────────────────────────

    @staticmethod
    def _bucket(features: list[float]) -> ObservationKey:
        tool_calls = features[0]
        if tool_calls <= 1:
            tc_bucket = 1
        elif tool_calls <= 3:
            tc_bucket = 2
        else:
            tc_bucket = 4

        risk_map = {0.0: "low", 0.5: "medium", 1.0: "high"}
        risk = risk_map.get(features[3], "low")

        return ObservationKey(
            tool_calls_bucket=tc_bucket,
            result_large=features[1] > 0.5,
            chaining=features[2] > 0.5,
            risk=risk,
        )


def _estimate_cost(mode: str, tokens_in: int, tokens_out: int) -> float:
    token_cost = (
        tokens_in  / 1000 * COST_PER_1K_INPUT_TOKENS
        + tokens_out / 1000 * COST_PER_1K_OUTPUT_TOKENS
    )
    return token_cost + (INFRA_COST_PER_CODE_EXEC if mode == "code" else 0.0)
