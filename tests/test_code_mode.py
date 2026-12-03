"""Tests for Code Mode: Deno sandbox, tool bridge, stubs, gateway and router fallback."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from codemode import DenoCodeRunner, Limits, ToolDeniedError, find_deno, generate_stubs
from gateway import mcp_pool, server
from policy.engine import PolicyEngine
from retrieval.tool_specs import load_tool_specs

needs_deno = pytest.mark.skipif(find_deno() is None, reason="Deno is not installed")


def run(coro):
    return asyncio.run(coro)


async def fake_bridge(tool, args):
    if tool == "communication__send_email":
        raise ToolDeniedError("write tools are blocked in Code Mode")
    if tool == "broken__tool":
        raise RuntimeError("server exploded")
    return {"tool": tool, "args": args, "rows": [{"amount": i} for i in range(1000)]}


@pytest.fixture
def runner():
    return DenoCodeRunner()


def _run(runner, code, **kwargs):
    limits = kwargs.pop("limits", Limits(timeout_s=5))
    return run(runner.run_code(code, limits, bridge=kwargs.pop("bridge", fake_bridge), **kwargs))


# ─── Sandbox basics ──────────────────────────────────────────────────────────

@needs_deno
class TestSandboxBasics:
    def test_return_value_and_stdout(self, runner):
        res = _run(runner, 'console.log("hello", {a: 1}); return 2 + 2;')
        assert res.ok and res.result == 4
        assert "hello" in res.stdout
        assert res.code_failed is False

    def test_context_injection(self, runner):
        res = _run(runner, "return context.x * 2;", context={"x": 21})
        assert res.result == 42

    def test_runtime_error_sets_fallback_signal(self, runner):
        res = _run(runner, 'throw new Error("boom");')
        assert not res.ok and res.code_failed
        assert res.error_type == "runtime"
        assert "boom" in res.error

    def test_syntax_error(self, runner):
        res = _run(runner, "return 1 +;")
        assert res.error_type == "syntax"

    def test_missing_deno_reports_unavailable(self):
        runner = DenoCodeRunner(deno_path="")
        runner.deno_path = None
        res = run(runner.run_code("return 1;"))
        assert res.error_type == "sandbox_unavailable" and res.code_failed


# ─── Tool bridge ─────────────────────────────────────────────────────────────

@needs_deno
class TestToolBridge:
    def test_raw_data_stays_in_sandbox(self, runner):
        code = """
        const res = await tools.database.run_query({ sql: "select" });
        const total = res.rows.reduce((sum, r) => sum + r.amount, 0);
        console.log(`total=${total}`);
        return { total };
        """
        res = _run(runner, code)
        assert res.ok, res.error
        assert res.result == {"total": 499500}
        assert res.stdout.strip() == "total=499500"
        assert res.tool_calls == [{"tool": "database__run_query", "status": "success"}]

    def test_call_by_full_name(self, runner):
        res = _run(runner, 'const r = await tools.call("database__run_query", {sql: "x"}); return r.args;')
        assert res.result == {"sql": "x"}

    def test_denied_call_fails_run(self, runner):
        res = _run(runner, 'await tools.communication.send_email({to: "a@b.c"});')
        assert res.error_type == "tool_denied"
        assert res.tool_calls[0]["status"] == "denied"

    def test_denied_call_can_be_caught(self, runner):
        code = """
        try { await tools.communication.send_email({}); }
        catch (e) { console.log(e.name); }
        return "done";
        """
        res = _run(runner, code)
        assert res.ok and "ToolDeniedError" in res.stdout

    def test_tool_error_reaches_script(self, runner):
        res = _run(runner, 'await tools.broken.tool({});')
        assert not res.ok and "server exploded" in res.error

    def test_no_bridge_means_no_tools(self, runner):
        res = _run(runner, 'await tools.database.run_query({});', bridge=None)
        assert not res.ok


# ─── Isolation and limits ────────────────────────────────────────────────────

@needs_deno
class TestIsolation:
    @pytest.mark.parametrize("code", [
        'return Deno.readTextFileSync("/etc/hosts");',
        'return Deno.env.get("HOME");',
        'return await fetch("https://example.com");',
        'return eval("1 + 1");',
        'return new Function("return 1")();',
        'return (async () => {}).constructor("return 1")();',
        'return (() => {}).constructor("return 1")();',
    ])
    def test_escape_attempts_fail(self, runner, code):
        res = _run(runner, code)
        assert not res.ok, code

    @pytest.mark.parametrize("code", [
        'return await import("file:///etc/hosts");',
        'return await import("data:text/javascript,export default 1");',
        'const m = "x"; return import.meta;',
    ])
    def test_import_keyword_blocked(self, runner, code):
        res = _run(runner, code)
        assert res.error_type == "blocked"

    def test_instanceof_function_still_works(self, runner):
        res = _run(runner, "return (() => 1) instanceof Function;")
        assert res.ok and res.result is True

    def test_timeout(self, runner):
        res = _run(runner, "while (true) {}", limits=Limits(timeout_s=1.5))
        assert res.error_type == "timeout"

    def test_memory_cap(self, runner):
        code = "const a = []; while (true) a.push(new Array(1e6).fill(1));"
        res = _run(runner, code, limits=Limits(timeout_s=10, memory_mb=64))
        assert res.error_type == "memory"

    def test_tool_call_limit(self, runner):
        code = 'for (let i = 0; i < 10; i++) await tools.database.run_query({}); return 1;'
        res = _run(runner, code, limits=Limits(timeout_s=5, max_tool_calls=3))
        assert res.error_type == "limit"
        assert len(res.tool_calls) == 3

    def test_output_cap(self, runner):
        res = _run(runner, 'for (let i = 0; i < 5000; i++) console.log("x".repeat(100));',
                   limits=Limits(timeout_s=5, max_output_bytes=2000))
        assert res.ok and len(res.stdout) < 2100
        assert "[output truncated]" in res.stdout


# ─── Stub generation ─────────────────────────────────────────────────────────

def _specs():
    raw = []
    for server_id, tags in [("database", []), ("communication", ["external"])]:
        raw += [{**t, "server_id": server_id} for t in mcp_pool._synthetic_tools(server_id, tags)]
    return load_tool_specs(raw)


class TestStubs:
    def test_declares_tools_and_params(self):
        stubs = generate_stubs(_specs())
        assert "declare const tools" in stubs
        assert "run_query(args: {" in stubs
        assert "sql: string;" in stubs
        assert '"database__run_query"' in stubs
        assert "BLOCKED in Code Mode" in stubs   # send_email is a write

    def test_schema_conversion(self):
        from codemode.stubs import _schema_to_ts
        schema = {
            "type": "object",
            "properties": {
                "n": {"type": "integer"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "mode": {"enum": ["a", "b"]},
                "weird-key": {"type": "boolean"},
            },
            "required": ["n"],
        }
        ts = _schema_to_ts(schema)
        assert "n: number;" in ts
        assert "tags?: string[];" in ts
        assert 'mode?: "a" | "b";' in ts
        assert '"weird-key"?: boolean;' in ts

    @needs_deno
    def test_stubs_are_valid_typescript(self, tmp_path):
        import subprocess
        path = tmp_path / "stubs.ts"
        path.write_text(generate_stubs(_specs()) + "\nexport {};\n")
        proc = subprocess.run([find_deno(), "check", "--quiet", str(path)],
                              capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr


# ─── Policy ──────────────────────────────────────────────────────────────────

class TestSandboxPolicy:
    def test_sandbox_writes_denied(self):
        engine = PolicyEngine("policy/policy.yaml")
        decision = engine.evaluate("call_tool", {
            "server_id": "communication", "tool_name": "send_email",
            "caller": "sandbox:t1", "risk_level": "low", "effect": "write",
        })
        assert decision.action == "deny" and decision.rule_id == "sandbox_read_only"

    def test_sandbox_reads_allowed(self):
        engine = PolicyEngine("policy/policy.yaml")
        decision = engine.evaluate("call_tool", {
            "server_id": "database", "tool_name": "run_query",
            "caller": "sandbox:t1", "risk_level": "low", "effect": "read",
        })
        assert decision.action == "allow"


# ─── Gateway /run_code end to end (real policy, stub pool, real Deno) ────────

def _configure(monkeypatch):
    pool = mcp_pool.MCPConnectionPool("gateway/servers.yaml")
    run(pool.connect_all())
    audit = MagicMock()
    router = MagicMock()
    approval = MagicMock()
    approval.request = AsyncMock(return_value=True)
    monkeypatch.setattr(server, "pool", pool, raising=False)
    monkeypatch.setattr(server, "policy", PolicyEngine("policy/policy.yaml"), raising=False)
    monkeypatch.setattr(server, "audit", audit, raising=False)
    monkeypatch.setattr(server, "router", router, raising=False)
    monkeypatch.setattr(server, "approval", approval, raising=False)
    monkeypatch.setattr(server, "runner", DenoCodeRunner(bridge_factory=server._make_sandbox_bridge),
                        raising=False)
    return pool, audit, router


@needs_deno
class TestRunCodeEndpoint:
    def test_read_tools_work_and_are_audited(self, monkeypatch):
        _, audit, router = _configure(monkeypatch)
        resp = run(server.run_code(server.RunCodeRequest(
            code='const r = await tools.database.run_query({sql: "select 1"}); return r.tool;',
            caller_id="agent",
        ), request=None))
        assert resp["ok"] and resp["result"] == "run_query"
        assert resp["fallback"] is None
        events = [c.args[0] for c in audit.log.call_args_list]
        assert "sandbox_call_tool" in events and "run_code" in events
        sandbox_call = next(c for c in audit.log.call_args_list if c.args[0] == "sandbox_call_tool")
        assert sandbox_call.kwargs["caller"].startswith("sandbox:")
        router.record_outcome.assert_called_once()
        assert router.record_outcome.call_args.kwargs["success"] is True

    def test_write_tool_blocked_by_policy(self, monkeypatch):
        _, _, router = _configure(monkeypatch)
        resp = run(server.run_code(server.RunCodeRequest(
            code='await tools.communication.send_email({to: "x@y.z", subject: "s", body: "b"});',
            caller_id="agent",
        ), request=None))
        assert resp["error_type"] == "tool_denied"
        assert resp["code_failed"] is True and resp["fallback"] == "trim"
        assert router.record_outcome.call_args.kwargs["success"] is False

    def test_destructive_and_unknown_tools(self, monkeypatch):
        _configure(monkeypatch)
        resp = run(server.run_code(server.RunCodeRequest(
            code='await tools.filesystem.delete_file({path: "/"});',
            caller_id="agent",
        ), request=None))
        assert not resp["ok"]

    def test_anonymous_caller_denied(self, monkeypatch):
        from fastapi import HTTPException
        _configure(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            run(server.run_code(server.RunCodeRequest(code="return 1;"), request=None))
        assert exc.value.status_code == 403

    def test_code_stubs_endpoint(self, monkeypatch):
        _configure(monkeypatch)
        resp = run(server.code_stubs(server.FindToolsRequest()))
        assert "database__run_query" in resp["tools"]
        assert "declare const tools" in resp["stubs"]


# ─── Router fallback ─────────────────────────────────────────────────────────

class TestRouterFallback:
    def _route(self, runner):
        from router.adaptive import AdaptiveRouter

        pool = MagicMock()
        pool.call_tool = AsyncMock(return_value={"output": "direct result"})
        router = AdaptiveRouter(pool, runner, audit=None)
        result = run(router.route(
            task_id="t-fallback",
            description="search the web then summarize the results",
            server_id="web_search",
            tool_name="search_web",
            arguments={"query": "example"},
        ))
        return router, pool, result

    def test_code_failure_falls_back_to_direct(self):
        runner = MagicMock()
        runner.execute = AsyncMock(return_value={"ok": False, "error": "timeout", "code_failed": True})
        router, pool, result = self._route(runner)
        assert result["execution_mode"] == "direct"
        assert result["fallback_from"] == "code"
        assert result["result"] == {"output": "direct result"}
        pool.call_tool.assert_awaited_once()
        assert router._stats["code"].success_rate == 0.0

    @needs_deno
    def test_generated_code_runs_in_real_sandbox(self):
        async def bridge(tool, args):
            return {"via": tool, "args": args}

        runner = DenoCodeRunner(bridge_factory=lambda *_: bridge)
        _, pool, result = self._route(runner)
        assert result["execution_mode"] == "code"
        assert result["result"] == {"via": "web_search__search_web", "args": {"query": "example"}}
        pool.call_tool.assert_not_awaited()
