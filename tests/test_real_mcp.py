"""Real-MCP mode: the gateway talks to real MCP servers over stdio."""

from __future__ import annotations

import asyncio
import importlib.util
from types import SimpleNamespace

import pytest

from gateway.mcp_pool import MCPConnectionPool, _decode_result

needs_mcp = pytest.mark.skipif(importlib.util.find_spec("mcp") is None,
                               reason="mcp SDK not installed")


def text_block(text):
    return SimpleNamespace(type="text", text=text)


class TestDecodeResult:
    def test_structured_content_wins(self):
        res = SimpleNamespace(content=[text_block("{}")], is_error=False,
                              structured_content={"count": 2})
        assert _decode_result(res) == {"count": 2}

    def test_json_text(self):
        res = SimpleNamespace(content=[text_block('{"a": 1}')], is_error=False,
                              structured_content=None)
        assert _decode_result(res) == {"a": 1}

    def test_plain_text(self):
        res = SimpleNamespace(content=[text_block("hello")], is_error=False,
                              structured_content=None)
        assert _decode_result(res) == {"text": "hello"}

    def test_error_raises(self):
        res = SimpleNamespace(content=[text_block("boom")], is_error=True,
                              structured_content=None)
        with pytest.raises(RuntimeError, match="boom"):
            _decode_result(res)


@needs_mcp
def test_real_company_servers(tmp_path, monkeypatch):
    config = tmp_path / "servers.yaml"
    config.write_text("""
mode: real
servers:
  - id: billing
    command: ["python", "-m", "demo_servers.company_server", "billing"]
    tags: [billing, read, internal]
  - id: communication
    command: ["python", "-m", "demo_servers.company_server", "outbox"]
    tags: [communication, write, external]
  - id: missing
    command: ["definitely-not-installed-mcp-server"]
""")
    outbox = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("OUTBOX_PATH", str(outbox))
    monkeypatch.setenv("COMPANY_DB", str(tmp_path / "company.db"))

    async def scenario():
        pool = MCPConnectionPool(str(config))
        await pool.connect_all()
        try:
            assert pool.servers["billing"].connected
            assert not pool.servers["missing"].connected       # skipped, not fatal
            names = {t["name"] for t in await pool.find_tools()}
            assert {"list_invoices", "get_invoice", "send_email"} <= names
            unpaid = await pool.call_tool("billing", "list_invoices", {"status": "unpaid"})
            one = await pool.call_tool("billing", "get_invoice", {"invoice_id": "INV-00042"})
            sent = await pool.call_tool("communication", "send_email",
                                        {"to": "a@b.example", "subject": "s", "body": "b"})
            with pytest.raises(Exception):
                await pool.call_tool("billing", "get_invoice", {"invoice_id": "nope"})
            return unpaid, one, sent
        finally:
            await pool.disconnect_all()

    unpaid, one, sent = asyncio.run(scenario())
    assert unpaid["count"] > 0 and all(r["status"] == "unpaid" for r in unpaid["invoices"])
    assert one["invoice_id"] == "INV-00042"
    assert sent["sent"] is True and "a@b.example" in outbox.read_text()
