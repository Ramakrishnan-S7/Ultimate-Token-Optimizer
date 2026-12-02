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


# ─── Feature Extractor Tests ──────────────────────────────────────────────────

class TestFeatureExtractor:
    def setup_method(self):
        from router.feature_extractor import FeatureExtractor
        self.fx = FeatureExtractor()

    def _extract(self, description="do something", tool_name="search_web",
                 arguments=None, risk_level="low"):
        return self.fx.extract(
            description=description,
            tool_name=tool_name,
            arguments=arguments or {"query": "test"},
            risk_level=risk_level,
            direct_success_rate=0.9,
            code_success_rate=0.85,
            direct_avg_latency=100.0,
        )

    def test_feature_vector_length(self):
        f = self._extract()
        assert len(f) == 8

    def test_high_risk_score(self):
        f = self._extract(risk_level="high")
        assert f[3] == 1.0

    def test_low_risk_score(self):
        f = self._extract(risk_level="low")
        assert f[3] == 0.0

    def test_chaining_detected(self):
        f = self._extract(description="search the web then save the results")
        assert f[2] == 1.0

    def test_no_chaining(self):
        f = self._extract(description="just search the web")
        assert f[2] == 0.0

    def test_large_result_tool(self):
        f = self._extract(tool_name="run_query")
        assert f[1] > 0.0

    def test_all_features_in_range(self):
        for risk in ("low", "medium", "high"):
            f = self._extract(risk_level=risk)
            assert all(0.0 <= x <= 10.0 for x in f), f"out of range: {f}"


# ─── Adaptive Mode Selection Tests ────────────────────────────────────────────

class TestAdaptiveRouterModes:
    def test_large_single_call_uses_trim_path(self):
        from router.adaptive import AdaptiveRouter

        features = [1.0, 1.0, 0.0, 0.0, 0.5, 0.9, 0.85, 0.1]
        assert AdaptiveRouter._heuristic(features) == "direct"

    def test_chained_task_uses_code_path(self):
        from router.adaptive import AdaptiveRouter

        features = [2.0, 0.4, 1.0, 0.0, 0.5, 0.9, 0.85, 0.1]
        assert AdaptiveRouter._heuristic(features) == "code"

    def test_many_calls_use_code_path(self):
        from router.adaptive import AdaptiveRouter

        features = [4.0, 0.2, 0.0, 0.0, 0.5, 0.9, 0.85, 0.1]
        assert AdaptiveRouter._heuristic(features) == "code"

    def test_learned_model_cannot_send_simple_task_to_code(self):
        from router.adaptive import AdaptiveRouter

        router = AdaptiveRouter(pool=None, runner=None, audit=None)
        router._model = MagicMock()
        router._model.predict_proba.return_value = [[0.0, 1.0]]
        features = [1.0, 1.0, 0.0, 0.0, 0.5, 0.9, 0.85, 0.1]

        assert router._decide(features, "low") == "direct"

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
            description="search the web then summarize the results",
            server_id="web_search",
            tool_name="search_web",
            arguments={"query": "example"},
        ))

        assert result["mode"] == "code"
        assert result["execution_mode"] == "code"


# ─── Code Runner Tests ────────────────────────────────────────────────────────

class TestCodeRunner:
    @pytest.fixture
    def runner(self):
        from router.code_runner import CodeRunner
        return CodeRunner()

    def test_simple_math(self, runner):
        result = asyncio.run(
            runner.execute("result = 2 + 2")
        )
        assert result["result"] == 4
        assert result["error"] is None

    def test_print_captured(self, runner):
        result = asyncio.run(
            runner.execute("print('hello world')")
        )
        assert "hello world" in result["stdout"]

    def test_timeout(self, runner):
        code = "import time; time.sleep(12)"
        result = asyncio.run(
            runner.execute(code)
        )
        assert result["error"] is not None
        assert "timed out" in result["error"].lower() or result["error"]

    def test_blocked_import(self, runner):
        result = asyncio.run(
            runner.execute("import os; result = os.listdir('/')")
        )
        # os is not in safe builtins, so this should raise NameError
        assert result["error"] is not None or result["result"] is None

    def test_context_injection(self, runner):
        result = asyncio.run(
            runner.execute("result = x * 2", context={"x": 21})
        )
        assert result["result"] == 42


# ─── Trade-off Model Tests ────────────────────────────────────────────────────

class TestTradeoffModel:
    @pytest.fixture
    def model(self):
        from router.tradeoff_model import TradeoffModel
        return TradeoffModel()

    def _features(self, tool_calls=1, large=False, chain=False, risk="low"):
        risk_score = {"low": 0.0, "medium": 0.5, "high": 1.0}[risk]
        return [tool_calls, 1.0 if large else 0.0, 1.0 if chain else 0.0,
                risk_score, 0.5, 0.9, 0.85, 0.1]

    def test_crossover_unknown_before_data(self, model):
        f = self._features()
        cp = model.crossover_point(f)
        assert cp["cost_winner"] == "unknown"

    def test_crossover_after_observations(self, model):
        f = self._features(tool_calls=1)
        # Direct is fast and cheap for simple calls
        for _ in range(5):
            model.record(f, "direct", True,  50.0,  100, 50)
            model.record(f, "code",   True, 300.0, 1000, 500)
        cp = model.crossover_point(f)
        assert cp["cost_winner"] == "direct"
        assert cp["latency_winner"] == "direct"

    def test_pareto_prefers_accurate(self, model):
        f = self._features(chain=True, large=True)
        for _ in range(10):
            model.record(f, "direct", False, 100.0)   # direct fails often
            model.record(f, "code",   True,  400.0)   # code always succeeds
        mode = model.pareto_mode(f, {"accuracy": 0.8, "cost": 0.1, "latency": 0.1})
        assert mode == "code"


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
        "features": [1.0, 0.0, 0.0, 0.0, 0.5, 0.9, 0.85, 0.1],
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
