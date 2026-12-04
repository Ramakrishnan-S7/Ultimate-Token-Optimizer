"""
router/choose_route.py
----------------------
Rule-based TRIM vs CODE routing from tool tags (the plan's `choose_route`).

    Task profile                                   Route
    One tool, small result                         TRIM  (no overhead)
    Writes (send/delete/pay) or external data      TRIM  (every call visible and checkable)
    Multi-step or bulk data, read-only, internal   CODE  (raw data stays in the sandbox)
    Code failed or timed out                       TRIM  (safe fallback)

Risk is checked on the top 3 tools; "bulk" only on the best match. The loop
words and cutoffs are starting guesses; tune them on a benchmark.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from retrieval.models import ToolSpec

TOP_N = 3

LOOP_WORDS = (
    "each", "every", "all", "per", "total", "totals", "sum", "average", "avg",
    "count", "how many", "group", "grouped", "across", "compare", "top",
    "rank", "most", "least", "summarize", "summarise", "then", "for every",
    "breakdown", "aggregate",
)
_LOOP_RE = re.compile(
    r"\b(" + "|".join(re.escape(w) for w in sorted(LOOP_WORDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


@dataclass
class RouteDecision:
    route: str          # "TRIM" | "CODE"
    reason: str
    risky: bool
    complex: bool


def wants_loop(task: str) -> bool:
    """True if the task text asks for looping, aggregating or chaining."""
    return bool(_LOOP_RE.search(task or ""))


def decide_route(
    task: str,
    tools: Iterable[ToolSpec],
    code_failed: bool = False,
    risk_level: str = "low",
) -> RouteDecision:
    top = list(tools)[:TOP_N]
    risky_tools = [
        t.name for t in top
        if t.meta.get("effect") == "write" or t.meta.get("source") == "external"
    ]
    # Risk looks at the top 3 (be conservative); bulk looks only at the best
    # match, otherwise a simple lookup that merely *ranks* a list_* tool
    # second would be sent to CODE.
    many_tools = [t.name for t in top[:1] if t.meta.get("returns") == "many"]
    loop = wants_loop(task)
    is_risky = bool(risky_tools) or risk_level == "high"
    is_complex = loop or bool(many_tools)

    if code_failed:
        return RouteDecision("TRIM", "code failed or timed out; falling back to step-by-step calls",
                             is_risky, is_complex)
    if is_risky:
        why = (f"write or external tools: {', '.join(risky_tools)}"
               if risky_tools else "caller marked the task high risk")
        return RouteDecision("TRIM", f"risky ({why}); every call must be visible and checkable",
                             is_risky, is_complex)
    if not is_complex:
        return RouteDecision("TRIM", "simple task: one tool, small result", is_risky, is_complex)
    why = []
    if many_tools:
        why.append(f"bulk results from {', '.join(many_tools)}")
    if loop:
        why.append("task needs looping or aggregation")
    return RouteDecision("CODE", "; ".join(why) + "; read-only and internal, so raw data can stay in the sandbox",
                         is_risky, is_complex)


def choose_route(task: str, tools: Iterable[ToolSpec], code_failed: bool = False) -> str:
    """Contract from the plan: returns "TRIM" or "CODE"."""
    return decide_route(task, tools, code_failed).route
