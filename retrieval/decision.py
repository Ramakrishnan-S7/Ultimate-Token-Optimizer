"""Confidence-aware, deterministic selection of a single MCP tool."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import yaml

from retrieval.models import ToolSpec


_DEFAULT_CONFIG = Path(__file__).with_name("selection.yaml")
_INTENTS: tuple[tuple[str, re.Pattern[str], set[str]], ...] = (
    (
        "weather",
        re.compile(r"\b(?:weather|forecast|temperature)\b", re.I),
        {"weather"},
    ),
    (
        "search",
        re.compile(
            r"\b(?:search|look\s+up|lookup|browse|research)\b|"
            r"\bfind\b.{0,50}\b(?:on|in)\s+(?:the\s+)?(?:web|internet)\b",
            re.I,
        ),
        {"search"},
    ),
    (
        "file_read",
        re.compile(r"\b(?:read|open|view)\b.{0,40}\b(?:file|document)\b", re.I),
        {"filesystem", "read"},
    ),
    (
        "file_write",
        re.compile(r"\b(?:write|save|create)\b.{0,40}\b(?:file|document)\b", re.I),
        {"filesystem", "write"},
    ),
    (
        "email",
        re.compile(r"\b(?:send|email)\b.{0,40}\b(?:email|message)\b|\bemail\b", re.I),
        {"communication"},
    ),
    (
        "database",
        re.compile(r"\b(?:sql|database|run\s+(?:a\s+)?query)\b", re.I),
        {"database"},
    ),
)


@dataclass
class ToolSelection:
    decision: str
    selected_tool: ToolSpec | None
    candidates: list[ToolSpec]
    reason: str
    intent: str | None
    top_score: float | None
    score_margin: float | None


class ToolDecisionEngine:
    """Direct-select only when intent, relevance, and score margin are clear."""

    def __init__(
        self,
        config_path: str | Path = _DEFAULT_CONFIG,
        min_score: float | None = None,
        min_margin: float | None = None,
    ):
        with Path(config_path).open(encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
        self.min_score = float(
            config.get("minimum_score", 0.6)
            if min_score is None
            else min_score
        )
        self.min_margin = float(
            config.get("minimum_margin", 0.15)
            if min_margin is None
            else min_margin
        )
        if not 0.0 <= self.min_score <= 1.0:
            raise ValueError("minimum_score must be between 0 and 1")
        if not 0.0 <= self.min_margin <= 1.0:
            raise ValueError("minimum_margin must be between 0 and 1")

    def decide(
        self,
        request: str,
        candidates: Iterable[ToolSpec],
        denied_tools: set[str] | None = None,
    ) -> ToolSelection:
        allowed = [
            tool
            for tool in candidates
            if tool.name not in (denied_tools or set())
        ]
        if not allowed:
            return self._fallback([], "No permitted matching tools are available")

        intent, matching_tags = _detect_intent(request)
        if intent is None:
            return self._fallback(
                allowed,
                "The request does not express a supported, unambiguous action",
            )

        relevant = [
            tool for tool in allowed
            if matching_tags.issubset(set(tool.tags))
        ]
        relevant.sort(key=lambda tool: (-tool.score, tool.name))
        if not relevant:
            return self._fallback(
                allowed,
                f"No candidate clearly supports the detected {intent} intent",
                intent,
            )

        top = relevant[0]
        second_score = relevant[1].score if len(relevant) > 1 else 0.0
        margin = top.score - second_score
        if top.score < self.min_score:
            return self._fallback(
                relevant,
                f"Top relevance {top.score:.3f} is below configured minimum "
                f"{self.min_score:.3f}",
                intent,
                top.score,
                margin,
            )
        if margin < self.min_margin:
            return self._fallback(
                relevant,
                f"Top candidates are too close (margin {margin:.3f}; "
                f"minimum {self.min_margin:.3f})",
                intent,
                top.score,
                margin,
            )

        return ToolSelection(
            decision="DIRECT_EXECUTION",
            selected_tool=top,
            candidates=relevant,
            reason=(
                f"Selected {top.name}: {intent} intent matched tool tags; "
                f"score={top.score:.3f}, margin={margin:.3f}"
            ),
            intent=intent,
            top_score=top.score,
            score_margin=margin,
        )

    @staticmethod
    def _fallback(
        candidates: list[ToolSpec],
        reason: str,
        intent: str | None = None,
        score: float | None = None,
        margin: float | None = None,
    ) -> ToolSelection:
        return ToolSelection(
            decision="AGENT_FALLBACK",
            selected_tool=None,
            candidates=candidates,
            reason=reason,
            intent=intent,
            top_score=score,
            score_margin=margin,
        )


def _detect_intent(request: str) -> tuple[str | None, set[str]]:
    matches = [
        (name, tags)
        for name, pattern, tags in _INTENTS
        if pattern.search(request)
    ]
    if len(matches) != 1:
        return None, set()
    return matches[0]
