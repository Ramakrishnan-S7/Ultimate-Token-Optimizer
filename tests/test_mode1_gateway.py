"""Tests for gateway-owned deterministic TRIM requests."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from gateway import mcp_pool, server
from policy.engine import PolicyDecision


def _search_tool():
    return {
        **mcp_pool._synthetic_tools("web_search", ["search", "read", "external"])[0],
        "server_id": "web_search",
    }


def _configure_gateway(monkeypatch, tools, call_action="allow", result=None):
    actions = {
        "find_tools": "allow",
        "call_tool": call_action,
    }

    def evaluate(operation, _context):
        action = actions.get(operation, "allow")
        return PolicyDecision(action, None, "test policy")

    pool = MagicMock()
    pool.servers = {"web_search": MagicMock()}
    pool.find_tools = AsyncMock(return_value=tools)
    pool.call_tool = AsyncMock(return_value=result or {"output": "stub result"})
    policy = MagicMock()
    policy.evaluate.side_effect = evaluate
    router = MagicMock()
    audit = MagicMock()
    approval = MagicMock()
    approval.request = AsyncMock(return_value=True)

    monkeypatch.setattr(server, "pool", pool, raising=False)
    monkeypatch.setattr(server, "policy", policy, raising=False)
    monkeypatch.setattr(server, "router", router, raising=False)
    monkeypatch.setattr(server, "audit", audit, raising=False)
    monkeypatch.setattr(server, "approval", approval, raising=False)
    return pool, policy, router, audit, approval


def test_execute_request_selects_extracts_executes_and_trims(monkeypatch):
    pool, _, router, audit, _ = _configure_gateway(
        monkeypatch,
        [_search_tool()],
        result={"output": "found three useful results", "internal": "hidden"},
    )

    response = asyncio.run(server.execute_request(server.ExecuteRequest(
        request="Search the web for the latest AI developments",
        caller_id="test-agent",
    )))

    assert response["decision"] == "DIRECT_EXECUTION"
    assert response["tool"]["name"] == "web_search__search_web"
    assert pool.call_tool.await_args.args == (
        "web_search",
        "search_web",
        {"query": "latest AI developments"},
    )
    assert response["result"]["output"] == {
        "value": "found three useful results",
        "untrusted": True,
    }
    assert "internal" not in response["result"]
    assert response["result_id"]
    assert router.record_outcome.called
    assert audit.log.call_args_list[0].args[0] == "select_tool"


def test_execute_request_asks_for_missing_email_arguments(monkeypatch):
    tool = {
        **mcp_pool._synthetic_tools("communication", ["communication", "write"])[0],
        "server_id": "communication",
    }
    pool, _, _, _, _ = _configure_gateway(monkeypatch, [tool])
    pool.servers = {"communication": MagicMock()}

    response = asyncio.run(server.execute_request(server.ExecuteRequest(
        request="Send an email",
        caller_id="test-agent",
    )))

    assert response["decision"] == "CLARIFICATION"
    assert response["missing_arguments"] == ["to", "subject", "body"]
    pool.call_tool.assert_not_awaited()


def test_execute_request_does_not_execute_ambiguous_intent(monkeypatch):
    tools = [
        _search_tool(),
        {
            **mcp_pool._synthetic_tools("web_search", ["search", "read", "external"])[0],
            "name": "search_articles",
            "description": "Search the web and return top results",
            "server_id": "web_search",
        },
    ]
    pool, _, _, _, _ = _configure_gateway(monkeypatch, tools)

    response = asyncio.run(server.execute_request(server.ExecuteRequest(
        request="Search the web for the latest AI developments",
        caller_id="test-agent",
    )))

    assert response["decision"] == "AGENT_FALLBACK"
    assert len(response["candidates"]) == 2
    pool.call_tool.assert_not_awaited()


def test_execute_request_respects_policy_denial(monkeypatch):
    pool, policy, _, _, _ = _configure_gateway(
        monkeypatch,
        [_search_tool()],
        call_action="deny",
    )

    response = asyncio.run(server.execute_request(server.ExecuteRequest(
        request="Search the web for recent news",
        caller_id="test-agent",
    )))

    assert response["decision"] == "AGENT_FALLBACK"
    assert response["candidates"] == []
    assert "permitted" in response["reason"]
    pool.call_tool.assert_not_awaited()
    assert policy.evaluate.called


def test_execute_request_waits_for_required_approval_before_tool_call(monkeypatch):
    events = []
    pool, policy, _, _, approval = _configure_gateway(
        monkeypatch,
        [_search_tool()],
        call_action="require_approval",
    )

    async def approve(*_args):
        events.append("approval")
        return True

    async def call(*_args):
        events.append("call")
        return {"output": "approved result"}

    approval.request.side_effect = approve
    pool.call_tool.side_effect = call

    response = asyncio.run(server.execute_request(server.ExecuteRequest(
        request="Search the web for recent news",
        caller_id="test-agent",
        risk_level="high",
    )))

    assert response["decision"] == "DIRECT_EXECUTION"
    assert events == ["approval", "call"]


def test_execute_request_maps_mcp_timeout_to_gateway_error(monkeypatch):
    pool, _, _, _, _ = _configure_gateway(monkeypatch, [_search_tool()])
    monkeypatch.setattr(server, "MCP_TOOL_TIMEOUT_SECONDS", 0.001)

    async def slow_call(*_args):
        await asyncio.sleep(0.05)

    pool.call_tool.side_effect = slow_call

    with pytest.raises(HTTPException) as error:
        asyncio.run(server.execute_request(server.ExecuteRequest(
            request="Search the web for recent news",
            caller_id="test-agent",
        )))

    assert error.value.status_code == 502
    assert "timed out" in error.value.detail


def test_demo_direct_path_does_not_import_or_call_openai(monkeypatch):
    from agents import demo_agent

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "decision": "DIRECT_EXECUTION",
                "tool": {"name": "web_search__search_web"},
                "result": {"output": "done"},
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(demo_agent.httpx, "AsyncClient", Client)

    result = asyncio.run(demo_agent.run_agent("Search the web for a topic"))

    assert result == '{"output": "done"}'


def test_demo_fallback_requires_api_key(monkeypatch):
    from agents import demo_agent

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "decision": "AGENT_FALLBACK",
                "reason": "Unsupported request",
                "candidates": [],
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(demo_agent.httpx, "AsyncClient", Client)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is missing"):
        asyncio.run(demo_agent.run_agent("Tell me a joke"))
