"""Smoke/integration tests for the five SQLite-backed company MCP servers.

Run from the repository root:
    python -m pytest tests/test_company_servers.py -v -s

The test starts real MCP subprocesses, but isolates all writes in a temporary
SQLite database and temporary outbox. It never touches the developer's live
company.db or outbox.jsonl.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from pathlib import Path

import pytest

from gateway.mcp_pool import MCPConnectionPool
from policy.engine import PolicyEngine
from retrieval.tool_specs import load_tool_specs


pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("mcp") is None,
    reason="mcp SDK is not installed",
)

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANY_SERVERS = ("billing", "orders", "crm", "communication", "inventory")
EXPECTED_COUNTS = {
    "billing": 7,
    "orders": 7,
    "crm": 8,
    "communication": 4,
    "inventory": 8,
}
EXPECTED_EFFECTS = {
    "communication__send_email": "write",
    "communication__list_outbox": "read",
    "communication__search_outbox": "read",
    "communication__outbox_summary": "read",
    "inventory__list_inventory": "read",
    "inventory__get_product": "read",
    "inventory__search_products": "read",
    "inventory__low_stock_alerts": "read",
    "inventory__inventory_summary": "read",
    "inventory__update_stock": "write",
    "inventory__adjust_stock": "write",
    "inventory__create_product": "write",
}


def _write_server_config(path: Path) -> None:
    """Create an isolated real-MCP config for the company servers."""
    path.write_text(
        """mode: real
servers:
  - id: billing
    transport: stdio
    command: ["python", "-m", "demo_servers.company_server", "billing"]
    tags: [billing, read, internal]
  - id: orders
    transport: stdio
    command: ["python", "-m", "demo_servers.company_server", "orders"]
    tags: [orders, read, internal]
  - id: crm
    transport: stdio
    command: ["python", "-m", "demo_servers.company_server", "crm"]
    tags: [crm, read, internal]
  - id: communication
    transport: stdio
    command: ["python", "-m", "demo_servers.company_server", "outbox"]
    tags: [communication, write, external]
  - id: inventory
    transport: stdio
    command: ["python", "-m", "demo_servers.company_server", "inventory"]
    tags: [inventory, read, write, internal]
""",
        encoding="utf-8",
    )


def test_company_servers_smoke_and_policy_metadata(tmp_path, monkeypatch):
    """Discover 34 tools, exercise all domains, and verify write approvals."""
    db_path = tmp_path / "company-smoke.db"
    outbox_path = tmp_path / "outbox-smoke.jsonl"
    config_path = tmp_path / "servers-smoke.yaml"
    _write_server_config(config_path)

    monkeypatch.setenv("COMPANY_DB", str(db_path))
    monkeypatch.setenv("OUTBOX_PATH", str(outbox_path))

    async def scenario():
        pool = MCPConnectionPool(str(config_path))
        await pool.connect_all()
        try:
            # 1. All five subprocess-backed MCP servers must connect.
            for server_id in COMPANY_SERVERS:
                assert pool.servers[server_id].connected, (
                    f"MCP server did not connect: {server_id}"
                )

            # 2. Confirm expected tool counts and metadata overrides.
            raw_tools = await pool.find_tools(server_ids=list(COMPANY_SERVERS))
            specs = load_tool_specs(raw_tools)
            assert len(specs) == sum(EXPECTED_COUNTS.values()) == 34

            counts = {server_id: 0 for server_id in COMPANY_SERVERS}
            effects = {spec.name: spec.meta["effect"] for spec in specs}
            for spec in specs:
                counts[spec.server] += 1
            assert counts == EXPECTED_COUNTS
            for tool_name, expected_effect in EXPECTED_EFFECTS.items():
                assert effects.get(tool_name) == expected_effect, (
                    f"{tool_name}: expected effect={expected_effect}, "
                    f"got {effects.get(tool_name)!r}"
                )

            # 3. Read smoke tests: at least one real call in every domain.
            invoices = await pool.call_tool(
                "billing", "list_invoices", {"status": "unpaid"}
            )
            assert invoices["count"] > 0
            invoice = await pool.call_tool(
                "billing", "get_invoice", {"invoice_id": "INV-00042"}
            )
            assert invoice["invoice_id"] == "INV-00042"

            order = await pool.call_tool("orders", "get_order", {"order_id": 1042})
            assert int(order["order_id"]) == 1042

            customer = await pool.call_tool(
                "crm", "get_customer", {"customer_id": "C0001"}
            )
            assert customer["customer_id"] == "C0001"

            outbox_summary = await pool.call_tool(
                "communication", "outbox_summary", {}
            )
            assert outbox_summary["total_messages"] == 0

            product = await pool.call_tool(
                "inventory", "get_product", {"product_id": "PRD-0001"}
            )
            assert product["product_id"] == "PRD-0001"

            # 4. Representative writes against disposable test data.
            marker = uuid.uuid4().hex[:10]

            created_invoice = await pool.call_tool(
                "billing",
                "create_invoice",
                {
                    "customer_id": "C0001",
                    "amount": 123.45,
                    "due_on": "2027-01-15",
                    "notes": f"automated-smoke-{marker}",
                },
            )
            assert created_invoice["created"] is True
            assert created_invoice["invoice_id"].startswith("INV-")

            created_order = await pool.call_tool(
                "orders",
                "create_order",
                {
                    "customer_id": "C0001",
                    "total": 123.45,
                    "items": [{"sku": "SMOKE-1", "quantity": 1}],
                    "shipping_address": "Automated test address",
                    "eta": "2027-01-20",
                },
            )
            assert created_order["created"] is True

            created_customer = await pool.call_tool(
                "crm",
                "create_customer",
                {
                    "name": "Automated Smoke Test",
                    "email": f"smoke-{marker}@example.test",
                    "tier": "test",
                    "region": "test",
                    "notes": "Temporary integration-test record",
                },
            )
            assert created_customer["created"] is True

            queued_email = await pool.call_tool(
                "communication",
                "send_email",
                {
                    "to": f"smoke-{marker}@example.test",
                    "subject": "Automated MCP smoke test",
                    "body": f"Test marker: {marker}",
                },
            )
            assert queued_email["status"] == "queued"
            assert outbox_path.exists()
            assert marker in outbox_path.read_text(encoding="utf-8")

            # Exercise stock adjustment and restore the starting quantity.
            starting_quantity = int(product["quantity"])
            increased = await pool.call_tool(
                "inventory",
                "adjust_stock",
                {
                    "product_id": "PRD-0001",
                    "change": 1,
                    "reason": f"automated smoke test {marker}",
                },
            )
            assert increased["quantity"] == starting_quantity + 1
            restored = await pool.call_tool(
                "inventory",
                "adjust_stock",
                {
                    "product_id": "PRD-0001",
                    "change": -1,
                    "reason": f"restore after automated smoke test {marker}",
                },
            )
            assert restored["quantity"] == starting_quantity

            # 5. Verify policy metadata: reads are allowed; writes require approval.
            policy = PolicyEngine(str(REPO_ROOT / "policy" / "policy.yaml"))
            policy_results = {}
            for spec in specs:
                decision = policy.evaluate(
                    "call_tool",
                    {
                        "server_id": spec.server,
                        "tool_name": spec.name.split("__", 1)[1],
                        "caller": "pytest-smoke-test",
                        "risk_level": "low",
                        "effect": spec.meta["effect"],
                        "source": spec.meta["source"],
                        "arg_source": "user",
                    },
                )
                expected = (
                    "require_approval"
                    if spec.meta["effect"] == "write"
                    else "allow"
                )
                assert decision.action == expected, (
                    f"Policy mismatch for {spec.name}: expected {expected}, "
                    f"got {decision.action}"
                )
                policy_results[spec.name] = decision.action

            return {
                "tool_count": len(specs),
                "server_counts": counts,
                "read_checks": 6,
                "write_checks": 6,
                "policy_checked_tools": len(policy_results),
            }
        finally:
            await pool.disconnect_all()

    result = asyncio.run(scenario())
    assert result["tool_count"] == 34
    assert result["read_checks"] == 6
    assert result["write_checks"] == 6
    assert result["policy_checked_tools"] == 34
