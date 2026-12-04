"""Projection, ranking, and compaction for MCP tool results."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, Iterable

import yaml

from trimming.models import TrimmedResult
from trimming.store import _default_store
from trimming.metrics import report_trim_metrics


_DEFAULT_RULES = Path(__file__).with_name("field_rules.yaml")
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9]+")


def trim_result(tool: str, raw: dict, task: str) -> TrimmedResult:
    """Trim a tool result without silently discarding information."""
    rules = _read_rules(_DEFAULT_RULES)
    allowlist = _allowlist(rules, tool)

    if not isinstance(raw, dict):
        raw = {"result": raw}

    projected, projected_fields = _project(raw, allowlist)
    compacted, null_count = _compact(projected)
    omitted_null_count = _count_nulls(raw) - _count_nulls(projected)
    null_count += omitted_null_count
    compacted, item_count_before, item_count_after = _trim_lists(
        compacted,
        task,
        top_n=5,
        allowlist=allowlist,
    )

    removed_parts = []
    omitted_fields = sorted(set(raw.keys()) - projected_fields)
    if omitted_fields:
        removed_parts.append(f"fields: {', '.join(omitted_fields)}")
    if null_count:
        removed_parts.append(f"{null_count} null value(s)")
    if item_count_before > item_count_after:
        removed_parts.append(
            f"{item_count_before - item_count_after} lower-ranked item(s)"
        )

    summary = _summary(compacted, item_count_before, item_count_after)
    removed = "; ".join(removed_parts) if removed_parts else "nothing"
    trimmed = bool(removed_parts)

    if removed_parts:
        summary = f"{summary}; trimmed {removed}; retrieve omitted data with its result_id"

    result_id = str(uuid.uuid4())
    source = _source_for_tool(tool)
    if source == "external":
        compacted = _mark_external_text_untrusted(compacted)

    _default_store.put(result_id, raw)
    report_trim_metrics(tool, raw, compacted)

    return TrimmedResult(
        result_id=result_id,
        source=source,
        summary=summary,
        data=compacted,
        trimmed=trimmed,
        removed=removed,
    )


def _read_rules(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        value = yaml.safe_load(handle) or {}
    return value if isinstance(value, dict) else {}


def _source_for_tool(tool: str) -> str:
    server_name = tool.split("__", 1)[0] if "__" in tool else ""
    servers_path = Path(__file__).parents[1] / "gateway" / "servers.yaml"
    try:
        with servers_path.open(encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
    except OSError:
        return "internal"
    for server in config.get("servers", []):
        if server.get("id") == server_name:
            tags = {str(tag).lower() for tag in server.get("tags", [])}
            if "external" in tags:
                return "external"
    if tool.lower().startswith(("search_web__", "search_web:", "search_web")):
        return "external"
    if "send_email" in tool.lower():
        return "external"
    return "internal"


def _mark_external_text_untrusted(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _mark_external_text_untrusted(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mark_external_text_untrusted(item) for item in value]
    if isinstance(value, str):
        return {"value": value, "untrusted": True}
    return value


def _allowlist(rules: dict[str, Any], tool: str) -> list[str]:
    tools = rules.get("tools", {})
    if isinstance(tools, dict):
        # Gateway passes namespaced names ("server__tool"); rules may use either.
        tool_rule = tools.get(tool) or tools.get(tool.split("__", 1)[-1])
        if isinstance(tool_rule, dict):
            fields = tool_rule.get("fields")
            if isinstance(fields, list):
                return [str(field) for field in fields]
    default = rules.get("safe_default_fields", [])
    if isinstance(default, list):
        return [str(field) for field in default]
    return ["output", "result", "results", "items", "status", "summary"]


def _project(raw: dict[str, Any], allowlist: Iterable[str]) -> tuple[dict[str, Any], set[str]]:
    allowed = set(allowlist)
    allowed.update(("results", "items", "rows"))
    projected = {}
    kept_fields = set()
    for key, value in raw.items():
        if key in allowed:
            projected[key] = value
            kept_fields.add(key)

    # Preserve scalar totals and counts when a tool result has no matching rule.
    if not projected:
        for key, value in raw.items():
            if isinstance(value, (str, int, float, bool)):
                projected[key] = value
                kept_fields.add(key)
    return projected, kept_fields


def _compact(value: Any) -> tuple[Any, int]:
    null_count = 0
    if isinstance(value, dict):
        compacted = {}
        for key, item in value.items():
            if item is None:
                null_count += 1
                continue
            compacted_item, nested_null_count = _compact(item)
            null_count += nested_null_count
            compacted[key] = compacted_item
        return compacted, null_count
    if isinstance(value, list):
        compacted_list = []
        for item in value:
            if item is None:
                null_count += 1
                continue
            compacted_item, nested_null_count = _compact(item)
            null_count += nested_null_count
            compacted_list.append(compacted_item)
        return compacted_list, null_count
    return value, null_count


def _count_nulls(value: Any) -> int:
    if isinstance(value, dict):
        return sum(
            1 if item is None else _count_nulls(item)
            for item in value.values()
        )
    if isinstance(value, list):
        return sum(
            1 if item is None else _count_nulls(item)
            for item in value
        )
    return 0


def _trim_lists(
    value: Any,
    task: str,
    top_n: int,
    allowlist: Iterable[str],
) -> tuple[Any, int, int]:
    before = 0
    after = 0
    if isinstance(value, dict):
        compacted = {}
        for key, item in value.items():
            if isinstance(item, list):
                before += len(item)
                ranked = sorted(
                    enumerate(item),
                    key=lambda pair: (
                        -_relevance(pair[1], task),
                        pair[0],
                    ),
                )
                kept = []
                for _, entry in ranked[:top_n]:
                    if isinstance(entry, dict):
                        projected, _ = _project(entry, allowlist)
                        kept.append(projected)
                    else:
                        kept.append(entry)
                after += len(kept)
                compacted[key] = kept
            else:
                nested, nested_before, nested_after = _trim_lists(
                    item,
                    task,
                    top_n,
                    allowlist,
                )
                before += nested_before
                after += nested_after
                compacted[key] = nested
        return compacted, before, after
    if isinstance(value, list):
        before = len(value)
        ranked = sorted(
            enumerate(value),
            key=lambda pair: (-_relevance(pair[1], task), pair[0]),
        )
        kept = []
        for _, entry in ranked[:top_n]:
            if isinstance(entry, dict):
                projected, _ = _project(entry, allowlist)
                kept.append(projected)
            else:
                kept.append(entry)
        after = len(kept)
        return kept, before, after
    return value, before, after


def _relevance(item: Any, task: str) -> float:
    task_terms = set(_TOKEN_PATTERN.findall(task.lower()))
    if not task_terms:
        return 0.0
    item_terms = set(_TOKEN_PATTERN.findall(str(item).lower()))
    return len(task_terms & item_terms)


def _summary(
    compacted: dict[str, Any],
    item_count_before: int,
    item_count_after: int,
) -> str:
    if item_count_before:
        summary = f"showing {item_count_after} of {item_count_before} results"
    else:
        summary = "showing compacted result"

    for key in ("total_amount", "total", "count", "row_count"):
        value = compacted.get(key)
        if value is not None:
            summary = f"{summary}; {key}={value}"
            break

    return summary
