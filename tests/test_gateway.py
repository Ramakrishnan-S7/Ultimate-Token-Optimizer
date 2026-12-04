"""
tests/test_gateway.py
---------------------
Integration-style tests for the MCP Adaptive Gateway.

Run with:
  pytest tests/ -v
"""

import asyncio
import pytest
import yaml
import tempfile
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


# ─── Policy Engine Tests ──────────────────────────────────────────────────────

class TestPolicyEngine:
    @pytest.fixture
    def policy_yaml(self, tmp_path):
        cfg = {
            "version": "1",
            "default_action": "allow",
            "rules": [
                {
                    "id": "block_delete",
                    "match": {"operation": "call_tool", "tool_name": ["delete_*"]},
                    "action": "deny",
                    "reason": "No deletes",
                },
                {
                    "id": "approve_high",
                    "match": {"risk_level": "high"},
                    "action": "require_approval",
                },
            ],
        }
        p = tmp_path / "policy.yaml"
        p.write_text(yaml.dump(cfg))
        return str(p)

    def test_deny_delete_tool(self, policy_yaml):
        from policy.engine import PolicyEngine
        engine = PolicyEngine(policy_yaml)
        decision = engine.evaluate("call_tool", {"tool_name": "delete_records"})
        assert decision.action == "deny"
        assert decision.rule_id == "block_delete"

    def test_allow_safe_tool(self, policy_yaml):
        from policy.engine import PolicyEngine
        engine = PolicyEngine(policy_yaml)
        decision = engine.evaluate("call_tool", {"tool_name": "search_web"})
        assert decision.action == "allow"

    def test_require_approval_high_risk(self, policy_yaml):
        from policy.engine import PolicyEngine
        engine = PolicyEngine(policy_yaml)
        decision = engine.evaluate("route_task", {"risk_level": "high"})
        assert decision.action == "require_approval"

    def test_glob_matching(self, policy_yaml):
        from policy.engine import PolicyEngine
        engine = PolicyEngine(policy_yaml)
        for name in ["delete_users", "delete_logs", "delete_all"]:
            d = engine.evaluate("call_tool", {"tool_name": name})
            assert d.action == "deny", f"{name} should be denied"


# ─── Adaptive Mode Selection Tests ────────────────────────────────────────────

class TestAdaptiveRouterModes:
    def test_route_reports_trim_for_direct_calls_and_cache_hits(self):
        from router.adaptive import AdaptiveRouter

        class FakePool:
            calls = 0

            async def call_tool(self, *_args):
                self.calls += 1
                return {"results": ["one", "two"]}

        class UnusedRunner:
            async def execute(self, *_args, **_kwargs):
                raise AssertionError("simple tasks should not use code mode")

        pool = FakePool()
        router = AdaptiveRouter(pool, UnusedRunner(), audit=None)
        task = {
            "task_id": "simple-task",
            "description": "get all results",
            "server_id": "web_search",
            "tool_name": "search_web",
            "arguments": {"query": "example"},
            "risk_level": "low",
        }

        first = asyncio.run(router.route(**task))
        second = asyncio.run(router.route(**{**task, "task_id": "cached-task"}))

        assert first["mode"] == "trim"
        assert first["execution_mode"] == "direct"
        assert second["mode"] == "trim"
        assert second["execution_mode"] == "cache"
        assert pool.calls == 1

    def test_chained_route_uses_code_mode(self):
        from router.adaptive import AdaptiveRouter

        class UnusedPool:
            async def call_tool(self, *_args):
                raise AssertionError("chained tasks should use code mode")

        class FakeRunner:
            async def execute(self, *_args, **_kwargs):
                return {"result": "combined", "error": None}

        router = AdaptiveRouter(UnusedPool(), FakeRunner(), audit=None)
        result = asyncio.run(router.route(
            task_id="chained-task",
            description="total unpaid amount per customer",
            server_id="billing",
            tool_name="list_invoices",
            arguments={"status": "unpaid"},
        ))

        assert result["mode"] == "code"
        assert result["execution_mode"] == "code"


# Code Mode runner tests live in tests/test_code_mode.py


# ─── Approval Hook Tests ──────────────────────────────────────────────────────

class TestApprovalHook:
    @pytest.fixture
    def hook(self):
        from gateway.approval import ApprovalHook
        return ApprovalHook()

    def test_approve_resolves(self, hook):
        async def scenario():
            # Schedule approval after 10ms
            async def approve_later():
                await asyncio.sleep(0.01)
                hook.decide("task-1", approved=True)
            asyncio.create_task(approve_later())
            return await hook.request("task-1", {"payload": "test"})

        result = asyncio.run(scenario())
        assert result is True

    def test_deny_resolves(self, hook):
        async def scenario():
            async def deny_later():
                await asyncio.sleep(0.01)
                hook.decide("task-2", approved=False)
            asyncio.create_task(deny_later())
            return await hook.request("task-2", {"payload": "test"})

        result = asyncio.run(scenario())
        assert result is False

    def test_decide_unknown_task(self, hook):
        result = hook.decide("nonexistent", approved=True)
        assert result is False


def test_route_task_returns_trimmed_result_with_explicit_mode(monkeypatch):
    from gateway import server

    mocked_policy = MagicMock()
    mocked_policy.evaluate.return_value = MagicMock(action="allow")
    mocked_router = MagicMock()
    mocked_router.route = AsyncMock(return_value={
        "mode": "trim",
        "execution_mode": "direct",
        "result": {"status": "ok", "unused": "drop this"},
        "requires_approval": False,
    })
    mocked_audit = MagicMock()
    monkeypatch.setattr(server, "policy", mocked_policy, raising=False)
    monkeypatch.setattr(server, "router", mocked_router, raising=False)
    monkeypatch.setattr(server, "audit", mocked_audit, raising=False)

    response = asyncio.run(server.route_task(server.RouteTaskRequest(
        description="check status",
        server_id="internal",
        tool_name="check_status",
    )))

    assert response["mode"] == "trim"
    assert response["execution_mode"] == "direct"
    assert response["result_id"]
    assert response["result"]["status"] == "ok"


def test_find_tools_ranks_candidates_from_the_user_query(monkeypatch):
    from gateway import server

    monkeypatch.setenv("TOOL_RETRIEVAL_MODE", "bm25")
    mocked_policy = MagicMock()
    mocked_policy.evaluate.return_value = MagicMock(action="allow")
    mocked_pool = MagicMock()
    mocked_pool.servers = {
        "web_search": MagicMock(),
        "communication": MagicMock(),
    }
    mocked_pool.find_tools = AsyncMock(return_value=[
        {
            "name": "search_web",
            "description": "Search the web for recent news",
            "input_schema": {"query": "string"},
            "server_id": "web_search",
        },
        {
            "name": "send_email",
            "description": "Send an email to a recipient",
            "input_schema": {"to": "string", "subject": "string"},
            "server_id": "communication",
        },
    ])
    mocked_audit = MagicMock()
    monkeypatch.setattr(server, "policy", mocked_policy, raising=False)
    monkeypatch.setattr(server, "pool", mocked_pool, raising=False)
    monkeypatch.setattr(server, "audit", mocked_audit, raising=False)

    response = asyncio.run(server.find_tools(
        server.FindToolsRequest(query="find recent web news"),
        MagicMock(),
    ))

    assert mocked_pool.find_tools.await_args.kwargs["query"] == ""
    assert response["tools"][0]["name"] == "web_search__search_web"
    assert len(response["tools"]) == 1
