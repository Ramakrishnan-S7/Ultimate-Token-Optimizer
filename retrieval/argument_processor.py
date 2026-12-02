"""Deterministic extraction and validation for routine MCP tool arguments."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from retrieval.models import ToolSpec


_EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_QUERY_FIELDS = {"q", "query", "search_query", "search_term", "text"}
_PATH_FIELDS = {"file", "file_path", "path"}
_SQL_FIELDS = {"query", "sql", "statement"}
_LEADING_QUERY_ACTION = re.compile(
    r"^\s*(?:please\s+)?"
    r"(?:(?:search|look\s+up|lookup|research|find)\s+"
    r"(?:(?:the\s+)?(?:web|internet)\s+)?"
    r"(?:(?:for|about|information\s+about)\s+)?)",
    re.I,
)


@dataclass
class ArgumentResult:
    status: str
    arguments: dict[str, Any] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


class ArgumentProcessor:
    """Extract only explicit or schema-safe values; never invent required data."""

    def process(
        self,
        request: str,
        tool: ToolSpec,
        supplied: dict[str, Any] | None = None,
    ) -> ArgumentResult:
        properties, required, additional = _schema_parts(tool.params)
        provided = dict(supplied or {})
        unknown = set(provided) - set(properties)
        errors: dict[str, str] = {}
        if unknown and not additional:
            for name in sorted(unknown):
                errors[name] = "is not an accepted argument"

        extracted = dict(provided)
        for name, definition in properties.items():
            if name in extracted:
                continue
            value = definition.get("default", _MISSING)
            if value is _MISSING:
                value = _extract_value(name, definition, request)
            if value is not _MISSING:
                extracted[name] = value

        validated: dict[str, Any] = {}
        missing: list[str] = []
        for name, value in extracted.items():
            definition = properties.get(name)
            if definition is None:
                if additional:
                    validated[name] = value
                continue
            try:
                validated[name] = _validate_value(name, value, definition)
            except ValueError as exc:
                errors[name] = str(exc)

        for name in required:
            if name not in validated and name not in errors:
                missing.append(name)

        if errors:
            return ArgumentResult("invalid", validated, missing, errors)
        if missing:
            return ArgumentResult("missing", validated, missing)
        return ArgumentResult("ready", validated)


_MISSING = object()


def _schema_parts(
    schema: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str], bool]:
    properties = schema.get("properties")
    if isinstance(properties, dict):
        normalized = {
            str(name): dict(definition)
            if isinstance(definition, dict)
            else {"type": str(definition)}
            for name, definition in properties.items()
        }
        required_value = schema.get("required", [])
        required = (
            [str(name) for name in required_value]
            if isinstance(required_value, list)
            else []
        )
        return (
            normalized,
            required,
            bool(schema.get("additionalProperties", True)),
        )

    normalized = {
        str(name): dict(definition)
        if isinstance(definition, dict)
        else {"type": str(definition)}
        for name, definition in schema.items()
        if name not in {"type", "required", "additionalProperties"}
    }
    return normalized, list(normalized), False


def _extract_value(
    name: str,
    definition: dict[str, Any],
    request: str,
) -> Any:
    explicit = _extract_explicit(name, request)
    if explicit is not _MISSING:
        return explicit

    normalized = name.lower()
    if normalized in {"to", "email", "recipient"}:
        match = _EMAIL_PATTERN.search(request)
        return match.group(0) if match else _MISSING

    if normalized in _QUERY_FIELDS and _has_string_type(definition):
        query = _query_text(request)
        return query if query else _MISSING

    if normalized in _PATH_FIELDS:
        return _extract_path(request)

    if normalized in _SQL_FIELDS:
        match = re.search(
            r"\b(?:SELECT|WITH)\b[\s\S]*?(?=(?:\s+then\b)|$)",
            request,
            flags=re.I,
        )
        return match.group(0).strip().rstrip(" .") if match else _MISSING

    return _MISSING


def _extract_explicit(name: str, request: str) -> Any:
    match = re.search(
        rf"(?:^|[\s,;]){re.escape(name)}\s*[:=]\s*"
        r"(?:\"([^\"]*)\"|'([^']*)'|"
        r"(.+?)(?=\s+[A-Za-z_][A-Za-z0-9_]*\s*[:=]|[,;\n]|$))",
        request,
        flags=re.I | re.S,
    )
    if not match:
        return _MISSING
    for group in match.groups():
        if group is not None:
            return group.strip()
    return ""


def _query_text(request: str) -> str:
    query = _LEADING_QUERY_ACTION.sub("", request, count=1).strip()
    query = re.sub(r"^(?:the\s+)?(?:web|internet)\s+", "", query, flags=re.I)
    query = re.sub(r"^(?:for|about)\s+", "", query, flags=re.I)
    query = re.sub(r"^the\s+", "", query, flags=re.I)
    query = re.sub(r"[?.!]+$", "", query).strip()
    return query


def _extract_path(request: str) -> Any:
    labeled = re.search(
        r"\b(?:file(?:name)?|path)\s+(?:at\s+)?"
        r"(?:\"([^\"]+)\"|'([^']+)'|([^\s,;]+))",
        request,
        flags=re.I,
    )
    if labeled:
        for group in labeled.groups():
            if group:
                return group.rstrip("?.!,")
    path = re.search(
        r"(?:[A-Za-z]:\\(?:[^\\\s]+\\)*[^\\\s]+|"
        r"(?:\.{0,2}/)?(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]{1,8})",
        request,
    )
    return path.group(0).rstrip("?.!,") if path else _MISSING


def _has_string_type(definition: dict[str, Any]) -> bool:
    value_type = definition.get("type", "string")
    return value_type == "string" or (
        isinstance(value_type, list) and "string" in value_type
    )


def _validate_value(name: str, value: Any, definition: dict[str, Any]) -> Any:
    value_type = definition.get("type")
    choices = value_type if isinstance(value_type, list) else [value_type]
    choices = [choice for choice in choices if isinstance(choice, str)]
    converted: Any = value

    if "string" in choices or not choices:
        if not isinstance(value, str):
            raise ValueError("must be a string")
    elif "integer" in choices:
        if isinstance(value, bool):
            raise ValueError("must be an integer")
        try:
            converted = int(value)
        except (TypeError, ValueError):
            raise ValueError("must be an integer") from None
        if str(converted) != str(value).strip():
            raise ValueError("must be an integer")
    elif "number" in choices:
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            converted = float(value)
        except (TypeError, ValueError):
            raise ValueError("must be a number") from None
    elif "boolean" in choices:
        if isinstance(value, bool):
            converted = value
        elif isinstance(value, str) and value.strip().lower() in {"true", "yes", "1"}:
            converted = True
        elif isinstance(value, str) and value.strip().lower() in {"false", "no", "0"}:
            converted = False
        else:
            raise ValueError("must be a boolean")
    elif "array" in choices:
        if not isinstance(value, list):
            raise ValueError("must be an array")
    elif "object" in choices:
        if not isinstance(value, dict):
            raise ValueError("must be an object")

    enum = definition.get("enum")
    if isinstance(enum, list):
        match = next(
            (
                choice
                for choice in enum
                if choice == converted
                or (
                    isinstance(choice, str)
                    and isinstance(converted, str)
                    and choice.casefold() == converted.casefold()
                )
            ),
            _MISSING,
        )
        if match is _MISSING:
            raise ValueError(f"must be one of {enum!r}")
        converted = match

    if definition.get("format") == "email" and isinstance(converted, str):
        if not _EMAIL_PATTERN.fullmatch(converted):
            raise ValueError("must be a valid email address")

    return converted
