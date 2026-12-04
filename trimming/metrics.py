"""Token counting and lightweight trimming metric hooks.

Counts are tokens of the serialized tool result (what the model would read),
not billed tokens for a whole request. The encoding follows the agent's
model (OPENAI_MODEL, default gpt-4o-mini → o200k_base); TOKEN_ENCODING
overrides it.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any, Callable

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_ENCODING = "o200k_base"


@lru_cache(maxsize=4)
def _encoding(model: str, override: str):
    """The tiktoken encoding, or None if tiktoken or its data is unavailable.

    tiktoken downloads encoding files on first use; a failure is cached so an
    offline gateway doesn't retry the download on every call.
    """
    try:
        import tiktoken

        if override:
            return tiktoken.get_encoding(override)
        try:
            return tiktoken.encoding_for_model(model)
        except KeyError:
            return tiktoken.get_encoding(DEFAULT_ENCODING)
    except Exception:  # noqa: BLE001 - ImportError, network or file errors
        return None


def _current_encoding():
    return _encoding(os.getenv("OPENAI_MODEL", DEFAULT_MODEL), os.getenv("TOKEN_ENCODING", ""))


def encoding_name() -> str:
    """Name of the tokenizer in use ("approx-4-chars" without tiktoken)."""
    enc = _current_encoding()
    return enc.name if enc is not None else "approx-4-chars"


MetricHook = Callable[[dict[str, Any]], None]


def count_tokens(text_or_obj: str | dict | list | int | float | bool | None) -> int:
    """Count tokens with tiktoken when available, otherwise a documented approximation."""
    if not isinstance(text_or_obj, str):
        text = json.dumps(text_or_obj, ensure_ascii=False)
    else:
        text = text_or_obj

    encoding = _current_encoding()
    if encoding is not None:
        return len(encoding.encode(text, disallowed_special=()))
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
