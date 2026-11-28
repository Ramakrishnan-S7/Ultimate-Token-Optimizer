"""
router/feature_extractor.py
----------------------------
Converts a task description + metadata into an 8-dimensional feature vector
used by AdaptiveRouter to decide between direct-call and code-mode execution.

Feature index map
─────────────────
0  estimated_tool_calls     float  predicted number of MCP calls this task needs
1  result_size_score        float  0=tiny, 1=huge (based on tool type heuristics)
2  chaining_needed          float  0/1 – do outputs feed subsequent inputs?
3  risk_score               float  0=low, 0.5=medium, 1.0=high
4  cache_hit_prob           float  0-1 estimated prob of a cache hit
5  direct_success_rate      float  rolling direct-mode success rate
6  code_success_rate        float  rolling code-mode success rate
7  direct_latency_norm      float  direct avg latency normalised to [0,1]
"""

from __future__ import annotations

import re
from typing import Any

# Keywords that imply result chaining
_CHAIN_KEYWORDS = {
    "then", "after", "next", "followed by", "and then", "use the result",
    "pipe", "combine", "merge", "aggregate", "join",
}

# Keywords that imply a large result
_LARGE_RESULT_KEYWORDS = {
    "all", "every", "list all", "dump", "export", "full", "complete",
    "entire", "bulk", "batch",
}

# Tool names associated with large outputs
_LARGE_OUTPUT_TOOLS = {
    "run_query", "export_csv", "fetch_all", "list_all", "read_file",
    "search_web", "get_logs",
}

# Tool names associated with multi-step chaining
_CHAINING_TOOLS = {
    "run_pipeline", "batch_process", "etl", "transform_and_send",
}

# Max latency we expect from a "direct" call (ms) for normalisation
_MAX_DIRECT_LATENCY_MS = 2000.0


class FeatureExtractor:
    def extract(
        self,
        description: str,
        tool_name: str,
        arguments: dict[str, Any],
        risk_level: str,
        direct_success_rate: float,
        code_success_rate: float,
        direct_avg_latency: float,
    ) -> list[float]:
        desc_lower = description.lower()
        args_str   = " ".join(str(v) for v in arguments.values()).lower()

        # Feature 0: estimated tool calls
        estimated_tool_calls = self._estimate_tool_calls(desc_lower, arguments)

        # Feature 1: result size score
        result_size_score = self._result_size_score(
            desc_lower, args_str, tool_name
        )

        # Feature 2: chaining needed
        chaining_needed = self._chaining_needed(
            desc_lower, args_str, tool_name
        )

        # Feature 3: risk score
        risk_score = {"low": 0.0, "medium": 0.5, "high": 1.0}.get(
            risk_level, 0.0
        )

        # Feature 4: cache hit probability
        # Simple proxy: short, stable argument payloads are more cache-friendly
        arg_tokens = len(args_str.split())
        cache_hit_prob = max(0.0, 1.0 - arg_tokens / 50.0)
        if any(k in args_str for k in ("now", "today", "latest", "current")):
            cache_hit_prob *= 0.1   # time-sensitive → unlikely to cache

        # Features 5-6: rolling success rates
        # Features 7: normalised latency
        direct_latency_norm = min(direct_avg_latency / _MAX_DIRECT_LATENCY_MS, 1.0)

        return [
            estimated_tool_calls,
            result_size_score,
            chaining_needed,
            risk_score,
            cache_hit_prob,
            direct_success_rate,
            code_success_rate,
            direct_latency_norm,
        ]

    # ── Sub-scorers ────────────────────────────────────────────────────────

    @staticmethod
    def _estimate_tool_calls(desc: str, arguments: dict) -> float:
        """
        Heuristic: count coordination words + argument nesting depth.
        """
        base = 1.0
        # Count explicit "then"/"and then" in description
        base += len(re.findall(r"\bthen\b|\band then\b", desc))
        # Argument nesting depth adds calls
        depth = _dict_depth(arguments)
        base += max(0, depth - 1) * 0.5
        return min(base, 10.0)

    @staticmethod
    def _result_size_score(desc: str, args_str: str, tool_name: str) -> float:
        score = 0.0
        for kw in _LARGE_RESULT_KEYWORDS:
            if kw in desc or kw in args_str:
                score += 0.3
        if tool_name in _LARGE_OUTPUT_TOOLS:
            score += 0.4
        return min(score, 1.0)

    @staticmethod
    def _chaining_needed(desc: str, args_str: str, tool_name: str) -> float:
        for kw in _CHAIN_KEYWORDS:
            if kw in desc:
                return 1.0
        if tool_name in _CHAINING_TOOLS:
            return 1.0
        return 0.0


def _dict_depth(d: Any, current: int = 0) -> int:
    if not isinstance(d, dict):
        return current
    if not d:
        return current + 1
    return max(_dict_depth(v, current + 1) for v in d.values())
