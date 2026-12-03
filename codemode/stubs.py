"""
codemode/stubs.py
-----------------
generate_stubs(tools) -> str

Turns tool specs (JSON Schema parameters) into TypeScript declarations that
the model reads before writing a Code Mode script. The declarations describe
the `tools` object the sandbox provides:

    const rows = await tools.database.run_query({ sql: "select ..." });
    // or, equivalently
    const rows = await tools.call("database__run_query", { sql: "select ..." });
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any, Iterable

from retrieval.models import ToolSpec

_IDENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

HEADER = """\
// Code Mode: write the BODY of an async function in TypeScript/JavaScript.
// - Call tools with `await tools.<server>.<tool>({...})` or `await tools.call("<server>__<tool>", {...})`.
// - Every tool call goes through the gateway's policy checks and audit log.
// - Tools that write or send (effect=write) are blocked in Code Mode; use direct calls for those.
// - Raw tool results stay in the sandbox. Only what you console.log() and the value you
//   `return` go back to the model, so filter and summarise before printing.
// - No imports, network, files, env vars, eval, or subprocesses.
"""


def generate_stubs(tools: Iterable[ToolSpec]) -> str:
    """Return TypeScript declarations for the given tools."""
    by_server: dict[str, list[ToolSpec]] = defaultdict(list)
    for spec in tools:
        by_server[spec.server].append(spec)

    names = sorted(spec.name for specs in by_server.values() for spec in specs)
    tool_name_type = " | ".join(json.dumps(n) for n in names) or "string"

    lines = [HEADER, f"type ToolName = {tool_name_type};", "", "declare const tools: {"]
    lines.append("  /** Call any tool by its full name, \"<server>__<tool>\". */")
    lines.append("  call(name: ToolName, args: Record<string, unknown>): Promise<unknown>;")

    for server in sorted(by_server):
        lines.append(f"  {_key(server)}: {{")
        for spec in sorted(by_server[server], key=lambda s: s.name):
            tool = spec.name.split("__", 1)[-1]
            lines.extend(_doc(spec, indent="    "))
            lines.append(f"    {_key(tool)}(args: {_schema_to_ts(spec.params, '    ')}): Promise<unknown>;")
        lines.append("  };")
    lines.append("};")
    lines.append("")
    lines.append("/** Optional values passed in by the caller of /run_code. */")
    lines.append("declare const context: Record<string, unknown>;")
    return "\n".join(lines) + "\n"


def _doc(spec: ToolSpec, indent: str) -> list[str]:
    parts = [_clean(spec.description)] if spec.description else []
    meta = spec.meta or {}
    if meta:
        parts.append(" ".join(f"{k}={v}" for k, v in sorted(meta.items())))
    if meta.get("effect") == "write":
        parts.append("BLOCKED in Code Mode (write action).")
    if not parts:
        return []
    if len(parts) == 1:
        return [f"{indent}/** {parts[0]} */"]
    return [f"{indent}/**"] + [f"{indent} * {p}" for p in parts] + [f"{indent} */"]


def _schema_to_ts(schema: Any, indent: str = "") -> str:
    """Convert a (subset of) JSON Schema to a TypeScript type expression."""
    if not isinstance(schema, dict) or not schema:
        return "Record<string, unknown>"

    if "enum" in schema and isinstance(schema["enum"], list):
        return " | ".join(json.dumps(v) for v in schema["enum"]) or "never"
    if "const" in schema:
        return json.dumps(schema["const"])
    for combo in ("anyOf", "oneOf"):
        if isinstance(schema.get(combo), list):
            return " | ".join(_schema_to_ts(s, indent) for s in schema[combo]) or "unknown"

    kind = schema.get("type")
    if isinstance(kind, list):
        return " | ".join(_schema_to_ts({**schema, "type": k}, indent) for k in kind)
    if kind == "string":
        return "string"
    if kind in ("number", "integer"):
        return "number"
    if kind == "boolean":
        return "boolean"
    if kind == "null":
        return "null"
    if kind == "array":
        item = _schema_to_ts(schema.get("items", {}), indent)
        if item == "Record<string, unknown>" and not schema.get("items"):
            item = "unknown"
        return f"Array<{item}>" if " " in item else f"{item}[]"

    props = schema.get("properties")
    if kind == "object" or isinstance(props, dict):
        if not isinstance(props, dict) or not props:
            return "Record<string, unknown>"
        required = set(schema.get("required") or [])
        inner = indent + "  "
        fields = []
        for name, sub in props.items():
            desc = sub.get("description") if isinstance(sub, dict) else None
            if desc:
                fields.append(f"{inner}/** {_clean(desc)} */")
            optional = "" if name in required else "?"
            fields.append(f"{inner}{_key(name)}{optional}: {_schema_to_ts(sub, inner)};")
        return "{\n" + "\n".join(fields) + f"\n{indent}}}"

    return "unknown"


def _key(name: str) -> str:
    return name if _IDENT.match(name) else json.dumps(name)


def _clean(text: str) -> str:
    return " ".join(str(text).split()).replace("*/", "* /")
