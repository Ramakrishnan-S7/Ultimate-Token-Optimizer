"""Token counting and lightweight trimming metric hooks."""

from __future__ import annotations

import json
from typing import Any, Callable


MetricHook = Callable[[dict[str, Any]], None]


def count_tokens(text_or_obj: str | dict | list | int | float | bool | None) -> int:
    """Count tokens with tiktoken when available, otherwise a documented approximation."""
    if not isinstance(text_or_obj, str):
        text = json.dumps(text_or_obj, ensure_ascii=False)
    else:
        text = text_or_obj

    try:
        import tiktoken

        encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text))
    except (ImportError, RuntimeError, ValueError):
        # Approximation: roughly 4 UTF-8 characters per token.
        if not text:
            return 0
        character_count = len(text.encode("utf-8"))
        return max(1, (character_count + 3) // 4)


_metric_hooks: list[MetricHook] = []


def add_metric_hook(hook: MetricHook) -> None:
    _metric_hooks.append(hook)


def clear_metric_hooks() -> None:
    _metric_hooks.clear()


def report_trim_metrics(
    tool: str,
    before: str | dict | list,
    after: str | dict | list,
) -> dict[str, Any]:
    before_tokens = count_tokens(before)
    after_tokens = count_tokens(after)
    metric = {
        "tool": tool,
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
        "saved_tokens": max(0, before_tokens - after_tokens),
        "trimmed": after_tokens < before_tokens,
    }
    for hook in list(_metric_hooks):
        hook(dict(metric))
    return metric
