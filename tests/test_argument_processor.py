"""Tests for schema-driven deterministic MCP argument processing."""

from retrieval.argument_processor import ArgumentProcessor
from retrieval.models import ToolSpec


def _tool(schema):
    return ToolSpec(
        name="test__tool",
        server="test",
        description="A test tool",
        params=schema,
    )


def test_extracts_search_query_from_natural_language():
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }

    result = ArgumentProcessor().process(
        "Search the web for the latest AI developments",
        _tool(schema),
    )

    assert result.status == "ready"
    assert result.arguments == {"query": "latest AI developments"}


def test_structured_values_are_converted_and_enum_checked():
    schema = {
        "type": "object",
        "properties": {
            "limit": {"type": "integer"},
            "enabled": {"type": "boolean"},
            "format": {"type": "string", "enum": ["json", "text"]},
        },
        "required": ["limit", "enabled", "format"],
        "additionalProperties": False,
    }

    result = ArgumentProcessor().process(
        "limit=12 enabled=yes format=JSON",
        _tool(schema),
    )

    assert result.status == "ready"
    assert result.arguments == {
        "limit": 12,
        "enabled": True,
        "format": "json",
    }


def test_required_arguments_missing_are_reported_without_invention():
    schema = {
        "type": "object",
        "properties": {
            "to": {"type": "string", "format": "email"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["to", "subject", "body"],
        "additionalProperties": False,
    }

    result = ArgumentProcessor().process(
        "send an email",
        _tool(schema),
    )

    assert result.status == "missing"
    assert result.missing == ["to", "subject", "body"]
    assert result.arguments == {}


def test_supplied_invalid_type_and_unknown_key_are_rejected():
    schema = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": ["count"],
        "additionalProperties": False,
    }

    result = ArgumentProcessor().process(
        "run the tool",
        _tool(schema),
        supplied={"count": "many", "unexpected": "value"},
    )

    assert result.status == "invalid"
    assert "count" in result.errors
    assert "unexpected" in result.errors


def test_defaults_and_legacy_simple_schema_are_supported():
    result = ArgumentProcessor().process(
        "search documentation",
        _tool({
            "query": "string",
            "limit": {"type": "integer", "default": 3},
        }),
    )

    assert result.status == "ready"
    assert result.arguments == {"query": "documentation", "limit": 3}


def test_extracts_only_explicit_email_fields():
    schema = {
        "type": "object",
        "properties": {
            "to": {"type": "string", "format": "email"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["to", "subject", "body"],
        "additionalProperties": False,
    }

    result = ArgumentProcessor().process(
        "send email to alex@example.com subject: Demo body: Hello Alex",
        _tool(schema),
    )

    assert result.status == "ready"
    assert result.arguments == {
        "to": "alex@example.com",
        "subject": "Demo",
        "body": "Hello Alex",
    }
