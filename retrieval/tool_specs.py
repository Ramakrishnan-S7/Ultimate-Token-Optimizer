"""Load and normalize MCP tool metadata for retrieval."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import Any, Iterable

import yaml

from retrieval.models import ToolSpec

_DEFAULT_TAGS_PATH = Path(__file__).with_name("tool_tags.yaml")
_WRITE_PATTERNS = ("send_*", "delete_*", "update_*", "create_*", "pay*")
_MANY_PATTERNS = ("list_*", "search_*")


def load_tool_specs(
    tools: Iterable[dict[str, Any]],
    tags_path: str | Path | None = None,
) -> list[ToolSpec]:
    """Normalize records returned by ``MCPConnectionPool.find_tools``.

    The loader accepts the current gateway shape, where ``server_id`` is
    attached to each tool and parameters are held in ``input_schema``.
    """
    overrides = _read_overrides(tags_path or _DEFAULT_TAGS_PATH)
    specs = []
    for raw_tool in tools:
        server = str(raw_tool.get("server_id", raw_tool.get("server", "")))
        tool_name = str(raw_tool.get("name", ""))
        if not server or not tool_name:
            raise ValueError("Each tool must contain a server_id and name")

        namespaced_name = f"{server}__{tool_name}"
        inferred = _infer_meta(tool_name, server, raw_tool)
        override = _find_override(overrides, namespaced_name, tool_name)
        inferred.update(override)
        specs.append(
            ToolSpec(
                name=namespaced_name,
                server=server,
                description=str(raw_tool.get("description", "")),
                params=_params(raw_tool.get("input_schema", raw_tool.get("params", {}))),
                meta=inferred,
                tags=sorted(
                    {
                        str(tag).lower()
                        for tag in raw_tool.get("tags", [])
                    }
                ),
            )
        )
    return specs


def _read_overrides(path: str | Path) -> dict[str, dict[str, str]]:
    with Path(path).open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle) or {}
    tools = config.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError("tool tags configuration must contain a mapping at 'tools'")
    return {
        str(pattern): {str(key): str(value) for key, value in values.items()}
        for pattern, values in tools.items()
        if isinstance(values, dict)
    }


def _find_override(
    overrides: dict[str, dict[str, str]],
    namespaced_name: str,
    tool_name: str,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    for pattern, values in overrides.items():
        if fnmatch.fnmatch(namespaced_name, pattern) or fnmatch.fnmatch(tool_name, pattern):
            merged.update(values)
    return merged


def _infer_meta(
    tool_name: str,
    server: str,
    raw_tool: dict[str, Any],
) -> dict[str, str]:
    lower_name = tool_name.lower()
    returns = "many" if any(fnmatch.fnmatch(lower_name, p) for p in _MANY_PATTERNS) else "one"
    effect = "write" if any(
        fnmatch.fnmatch(lower_name, pattern) for pattern in _WRITE_PATTERNS
    ) else "read"

    raw_tags = {str(tag).lower() for tag in raw_tool.get("tags", [])}
    server_tags = {str(tag).lower() for tag in raw_tool.get("server_tags", [])}
    if "write" in raw_tags:
        effect = "write"
    source = "external" if "external" in raw_tags or "external" in server_tags else "internal"
    return {"returns": returns, "effect": effect, "source": source}


def _params(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    raise ValueError("Tool input_schema/params must be a mapping")
