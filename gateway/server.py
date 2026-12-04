"""
gateway/server.py
-----------------
FastAPI gateway exposing tool discovery and execution endpoints:
  POST /find_tools   – discover available tools across MCP servers
  POST /execute_request – deterministic tool selection and routine execution
  POST /call_tool    – direct tool invocation (low-latency, high-control)
  POST /run_code     – Code Mode: agent-written TypeScript in a Deno sandbox
  POST /code_stubs   – TypeScript declarations of the tools for Code Mode
  POST /plan_task    – find tools for a task and choose TRIM vs CODE
  GET  /approvals    – pending approvals and active batch grants
  POST /approvals/{id}/decision – approve or deny a pending request
  POST /approvals/batch – ask once for approval of up to N calls of one tool

Execution requests pass through:
  1. PolicyEngine  – YAML-driven allow/deny/require-approval rules
  2. AdaptiveRouter – decides direct vs code-mode for /route_task
  3. ApprovalHook  – human-in-the-loop for risky ops
  4. AuditLog      – append-only structured log
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from gateway.mcp_pool import MCPConnectionPool
from gateway.approval import ApprovalHook
from gateway.metrics import TokenMetrics
from audit.logger import AuditLogger
from policy.engine import PolicyEngine, PolicyDecision
from policy.taint import TaintTracker, worst_source
from router.choose_route import decide_route
from router.adaptive import AdaptiveRouter
from codemode import DenoCodeRunner, Limits, ToolDeniedError, generate_stubs
from retrieval.argument_processor import ArgumentProcessor
from retrieval.decision import ToolDecisionEngine
from retrieval.models import ToolSpec
from retrieval.reranker import make_cross_encoder_reranker
from retrieval.tool_index import HybridIndex, build_index
from retrieval.tool_specs import load_tool_specs
from trimming.metrics import add_metric_hook, count_tokens
from trimming.store import expand
from trimming.trimmer import trim_result


# ─── Pydantic models ─────────────────────────────────────────────────────────

class FindToolsRequest(BaseModel):
    query: str = ""
    tags: list[str] = Field(default_factory=list)
    server_ids: list[str] = Field(default_factory=list)   # empty = all

class CallToolRequest(BaseModel):
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    server_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    caller_id: str = "anonymous"
    risk_level: str = "low"          # low | medium | high
    # Optional: where each argument's value came from (user|internal|external).
    # The gateway also detects this itself; a declaration can only lower trust.
    arg_sources: dict[str, str] = Field(default_factory=dict)
    # Optional: an approved batch (POST /approvals/batch) covering this call.
    batch_id: str | None = None

class CodeLimits(BaseModel):
    timeout_s: float = Field(default=10.0, gt=0, le=60)
    memory_mb: int = Field(default=128, ge=16, le=1024)
    max_tool_calls: int = Field(default=50, ge=0, le=500)
    max_output_bytes: int = Field(default=64_000, ge=1_000, le=1_000_000)

class RunCodeRequest(BaseModel):
    """Run an agent-written TypeScript/JavaScript script (function body) in Code Mode."""
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    code: str
    context: dict[str, Any] = Field(default_factory=dict)
    caller_id: str = "anonymous"
    risk_level: str = "low"
    limits: CodeLimits = Field(default_factory=CodeLimits)

class RouteTaskRequest(BaseModel):
    """Let the router decide mode automatically."""
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    description: str
    server_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    caller_id: str = "anonymous"
    risk_level: str = "low"

class PlanTaskRequest(BaseModel):
    """Find tools for a task and decide TRIM vs CODE before anything runs."""
    task: str
    code_failed: bool = False
    risk_level: str = "low"

class ApprovalDecisionRequest(BaseModel):
    approve: bool

class BatchApprovalRequest(BaseModel):
    caller_id: str
    server_id: str
    tool_name: str
    max_calls: int = Field(gt=0, le=1000)
    reason: str = ""

class ExecuteRequest(BaseModel):
    """Request deterministic gateway selection for a routine tool call."""
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    request: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    caller_id: str = "anonymous"
    risk_level: str = "low"


# ─── App lifecycle ────────────────────────────────────────────────────────────

pool: MCPConnectionPool
policy: PolicyEngine
router: AdaptiveRouter
approval: ApprovalHook
audit: AuditLogger
runner: DenoCodeRunner
taint: TaintTracker = TaintTracker()
token_metrics = TokenMetrics()
add_metric_hook(token_metrics.record_trim)
MCP_TOOL_TIMEOUT_SECONDS = float(os.getenv("MCP_TOOL_TIMEOUT_SECONDS", "30"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool, policy, router, approval, audit, runner, taint
    audit   = AuditLogger()
    policy  = PolicyEngine("policy/policy.yaml")
    pool    = MCPConnectionPool(os.getenv("MCP_SERVERS_CONFIG", "gateway/servers.yaml"))
    runner  = DenoCodeRunner(bridge_factory=_make_sandbox_bridge)
    approval = ApprovalHook()
    taint   = TaintTracker()
    token_metrics.reset()
    router  = AdaptiveRouter(pool, runner, audit)

    await pool.connect_all()
    yield
    await pool.disconnect_all()


app = FastAPI(
    title="MCP Adaptive Gateway",
    version="0.1.0",
    description="Learned routing policy gateway for MCP tool calls",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _check_policy(decision: PolicyDecision, request_id: str) -> None:
    if decision.action == "deny":
        raise HTTPException(status_code=403, detail=f"Policy denied: {decision.reason}")


def _rank_tool_specs(specs: list[ToolSpec], query: str) -> list[ToolSpec]:
    mode = os.getenv("TOOL_RETRIEVAL_MODE", "bm25").strip().lower()
    if mode not in {"bm25", "hybrid", "cascade"}:
        raise ValueError("TOOL_RETRIEVAL_MODE must be bm25, hybrid, or cascade")

    hybrid = mode in {"hybrid", "cascade"}
    reranker = None
    if mode == "cascade":
        model_name = os.getenv(
            "TOOL_CROSS_ENCODER_MODEL",
            "cross-encoder/ms-marco-MiniLM-L-6-v2",
        )
        reranker = make_cross_encoder_reranker(model_name)

    index = build_index(
        specs,
        hybrid=hybrid,
        embedding_option=os.getenv("TOOL_EMBEDDING_PROVIDER", "local"),
        reranker=reranker,
    )
    if hybrid and isinstance(index, HybridIndex) and index.embedder is None:
        raise RuntimeError(
            "Hybrid tool retrieval requires an embedding provider; "
            "install sentence-transformers or configure an available provider"
        )
    return index.find_tools(query, k=_selection_top_k())


def _selection_top_k() -> int:
    config_path = os.getenv(
        "TOOL_SELECTION_CONFIG",
        str(Path(__file__).parents[1] / "retrieval" / "selection.yaml"),
    )
    import yaml

    with open(config_path, encoding="utf-8") as handle:
        config = yaml.safe_load(handle) or {}
    top_k = int(config.get("top_k", 5))
    if top_k < 1:
        raise ValueError("tool selection top_k must be at least 1")
    return top_k


def _make_sandbox_bridge(
    task_id: str,
    risk_level: str,
    approved: bool,
    caller_id: str | None = None,
):
    """
    Build the tool bridge for one Code Mode run.

    Every `tools.call()` inside the sandbox lands here. The gateway applies the
    same policy as /call_tool (with caller "sandbox:<task_id>" and the tool's
    effect/source tags), logs the call, and returns the RAW result: data stays
    inside the sandbox, so it is not trimmed.
    """
    caller = f"sandbox:{task_id}"
    usage = {"raw_tokens": 0}   # raw tool data that stayed inside the sandbox

    async def bridge(tool: str, arguments: dict[str, Any]) -> Any:
        server_id, sep, tool_name = tool.partition("__")
        if not sep or not server_id or not tool_name:
            raise ValueError(f"tool name must look like 'server__tool', got {tool!r}")

        decision, _sources, meta = await check_policy(
            server_id, tool_name, arguments,
            caller=caller, risk_level=risk_level, taint_key=caller_id or caller,
        )
        blocked_reason = None
        if decision.action == "deny":
            blocked_reason = f"Policy denied: {decision.reason}"
        elif decision.action == "require_approval" and not approved:
            blocked_reason = (
                f"Needs approval ({decision.reason}); "
                "make this call directly instead of from Code Mode"
            )
        if blocked_reason:
            audit.log("sandbox_call_tool", request_id=task_id, server_id=server_id,
                      tool_name=tool_name, caller=caller, risk_level=risk_level,
                      status="denied", rule_id=decision.rule_id, error=blocked_reason)
            raise ToolDeniedError(blocked_reason)

        t0 = time.monotonic()
        status, error = "success", None
        try:
            raw = await asyncio.wait_for(
                pool.call_tool(server_id, tool_name, arguments),
                timeout=MCP_TOOL_TIMEOUT_SECONDS,
            )
            # Data seen in the sandbox can flow back via printed output.
            taint.record(caller_id or caller, raw, meta.get("source", "internal"))
            usage["raw_tokens"] += count_tokens(raw)
            return raw
        except asyncio.TimeoutError:
            status, error = "error", f"MCP tool call timed out after {MCP_TOOL_TIMEOUT_SECONDS:g}s"
            raise RuntimeError(error)
        except Exception as exc:
            status, error = "error", str(exc)
            raise
        finally:
            audit.log("sandbox_call_tool", request_id=task_id, server_id=server_id,
                      tool_name=tool_name, caller=caller, risk_level=risk_level,
                      status=status, error=error,
                      latency_ms=round((time.monotonic() - t0) * 1000, 2))

    bridge.usage = usage  # type: ignore[attr-defined]
    return bridge


async def _tool_meta(server_id: str, tool_name: str) -> dict[str, str]:
    """Return {returns, effect, source} tags for one tool ({} if unknown)."""
    current_pool = globals().get("pool")
    if current_pool is None or server_id not in current_pool.servers:
        return {}
    raw = await current_pool.find_tools(server_ids=[server_id])
    matches = [t for t in raw if t.get("name") == tool_name]
    if not matches:
        return {}
    return load_tool_specs(matches)[0].meta


async def check_policy(
    server_id: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    caller: str,
    risk_level: str = "low",
    declared_sources: dict[str, str] | None = None,
    taint_key: str | None = None,
) -> tuple[PolicyDecision, dict[str, str], dict[str, str]]:
    """
    The plan's check_policy(tool, args, arg_sources): policy for one tool call,
    including the tool's effect/source tags and where each argument came from.
    Returns (decision, arg_sources, tool_meta).
    """
    meta = await _tool_meta(server_id, tool_name)
    sources = taint.arg_sources(taint_key or caller, args, declared_sources)
    decision = policy.evaluate("call_tool", {
        "server_id": server_id,
        "tool_name": tool_name,
        "caller": caller,
        "risk_level": risk_level,
        "effect": meta.get("effect", ""),
        "source": meta.get("source", ""),
        "arg_source": worst_source(sources),
    })
    return decision, sources, meta


async def _maybe_approve(task_id: str, payload: dict) -> None:
    approved = await approval.request(task_id, payload)
    if not approved:
        raise HTTPException(status_code=403, detail="Approval denied by reviewer")


# ─── Endpoints ────────────────────────────────────────────────────────────────

@app.post("/find_tools")
async def find_tools(req: FindToolsRequest, request: Request):
    """Return tools matching query/tags from one or all MCP servers."""
    t0 = time.monotonic()
    request_id = str(uuid.uuid4())

    decision = policy.evaluate("find_tools", {"query": req.query, "caller": "gateway"})
    _check_policy(decision, request_id)

    tools = await pool.find_tools(
        query="",
        tags=req.tags,
        server_ids=req.server_ids or list(pool.servers.keys()),
    )
    retrieval_specs = load_tool_specs(tools)
    ranked_specs = (
        await run_in_threadpool(_rank_tool_specs, retrieval_specs, req.query)
        if req.query.strip()
        else retrieval_specs
    )
    tools = [
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.params,
            "server_id": spec.server,
            "score": spec.score,
            "meta": spec.meta,
        }
        for spec in ranked_specs
    ]

    latency_ms = round((time.monotonic() - t0) * 1000, 2)
    audit.log("find_tools", request_id=request_id, latency_ms=latency_ms,
              result_count=len(tools))

    return {"request_id": request_id, "tools": tools, "latency_ms": latency_ms}


@app.post("/call_tool")
async def call_tool(req: CallToolRequest, request: Request):
    """Direct tool invocation – passes through policy, approval, and audit."""
    return await _execute_tool(req)


async def _execute_tool(req: CallToolRequest) -> dict[str, Any]:
    t0 = time.monotonic()
    request_id = req.task_id

    decision, arg_sources, meta = await check_policy(
        req.server_id, req.tool_name, req.arguments,
        caller=req.caller_id, risk_level=req.risk_level,
        declared_sources=req.arg_sources,
    )
    if decision.action == "deny":
        audit.log("call_tool", request_id=request_id, server_id=req.server_id,
                  tool_name=req.tool_name, caller=req.caller_id,
                  risk_level=req.risk_level, status="denied",
                  rule_id=decision.rule_id, arg_sources=arg_sources,
                  error=decision.reason)
    _check_policy(decision, request_id)

    used_batch = None
    if decision.action == "require_approval":
        if req.batch_id and approval.consume_batch(
            req.batch_id, req.caller_id, req.server_id, req.tool_name,
        ):
            used_batch = req.batch_id
        else:
            await _maybe_approve(request_id, req.model_dump())

    try:
        result = await asyncio.wait_for(
            pool.call_tool(req.server_id, req.tool_name, req.arguments),
            timeout=MCP_TOOL_TIMEOUT_SECONDS,
        )
        taint.record(req.caller_id, result, meta.get("source", "internal"))
        trimmed = trim_result(
            f"{req.server_id}__{req.tool_name}",
            result,
            task=f"{req.tool_name} {' '.join(str(v) for v in req.arguments.values())}",
        )
        result = trimmed.data
        status = "success"
        error = None
    except asyncio.TimeoutError:
        result = None
        status = "error"
        error = f"MCP tool call timed out after {MCP_TOOL_TIMEOUT_SECONDS:g}s"
        router.record_outcome(request_id, "direct", success=False, latency_ms=0)
    except Exception as exc:
        result = None
        status = "error"
        error = str(exc)
        # update router's success-rate tracker
        router.record_outcome(request_id, "direct", success=False, latency_ms=0)

    latency_ms = round((time.monotonic() - t0) * 1000, 2)

    audit.log("call_tool", request_id=request_id, server_id=req.server_id,
              tool_name=req.tool_name, caller=req.caller_id,
              risk_level=req.risk_level, status=status,
              arg_sources=arg_sources, batch_id=used_batch,
              latency_ms=latency_ms, error=error)

    if status == "error":
        raise HTTPException(status_code=502, detail=error)

    router.record_outcome(request_id, "direct", success=True, latency_ms=latency_ms)
    return {
        "request_id": request_id,
        "result": result,
        "result_id": trimmed.result_id,
        "source": trimmed.source,
        "trimmed_summary": trimmed.summary,
        "arg_sources": arg_sources,
        "latency_ms": latency_ms,
        "mode": "direct",
    }


def _selection_payload(selection) -> dict[str, Any]:
    return {
        "decision": selection.decision,
        "reason": selection.reason,
        "intent": selection.intent,
        "top_score": selection.top_score,
        "score_margin": selection.score_margin,
        "candidates": [
            {
                "name": tool.name,
                "server_id": tool.server,
                "description": tool.description,
                "input_schema": tool.params,
                "score": tool.score,
                "tags": tool.tags,
            }
            for tool in selection.candidates
        ],
    }


@app.post("/execute_request")
async def execute_request(req: ExecuteRequest):
    """Select and execute a routine tool without a hosted model decision."""
    request_id = req.task_id
    discovery_policy = policy.evaluate(
        "find_tools",
        {"query": req.request, "caller": req.caller_id},
    )
    _check_policy(discovery_policy, request_id)

    raw_tools = await pool.find_tools(
        query="",
        server_ids=list(pool.servers.keys()),
    )
    specs = load_tool_specs(raw_tools)
    ranked = (
        await run_in_threadpool(_rank_tool_specs, specs, req.request)
        if req.request.strip()
        else []
    )

    denied = {
        tool.name
        for tool in ranked
        if policy.evaluate(
            "call_tool",
            {
                "server_id": tool.server,
                "tool_name": tool.name.split("__", 1)[-1],
                "caller": req.caller_id,
                "risk_level": req.risk_level,
            },
        ).action == "deny"
    }
    selector = ToolDecisionEngine()
    selection = selector.decide(req.request, ranked, denied_tools=denied)
    if selection.decision != "DIRECT_EXECUTION":
        audit.log(
            "select_tool",
            request_id=request_id,
            decision=selection.decision,
            reason=selection.reason,
            caller=req.caller_id,
            candidate_count=len(selection.candidates),
        )
        return _selection_payload(selection)

    selected = selection.selected_tool
    if selected is None:
        raise RuntimeError("Direct selection did not include a selected tool")

    arguments = ArgumentProcessor().process(
        req.request,
        selected,
        supplied=req.arguments,
    )
    if arguments.status != "ready":
        response = _selection_payload(selection)
        response.update({
            "decision": "CLARIFICATION",
            "reason": (
                "Required arguments are missing"
                if arguments.status == "missing"
                else "Arguments failed schema validation"
            ),
            "missing_arguments": arguments.missing,
            "argument_errors": arguments.errors,
        })
        audit.log(
            "select_tool",
            request_id=request_id,
            decision="CLARIFICATION",
            tool_name=selected.name,
            missing_arguments=arguments.missing,
            argument_errors=arguments.errors,
            caller=req.caller_id,
        )
        return response

    audit.log(
        "select_tool",
        request_id=request_id,
        decision="DIRECT_EXECUTION",
        reason=selection.reason,
        tool_name=selected.name,
        top_score=selection.top_score,
        score_margin=selection.score_margin,
        caller=req.caller_id,
    )
    result = await _execute_tool(CallToolRequest(
        task_id=request_id,
        server_id=selected.server,
        tool_name=selected.name.split("__", 1)[-1],
        arguments=arguments.arguments,
        caller_id=req.caller_id,
        risk_level=req.risk_level,
    ))
    return {
        "decision": "DIRECT_EXECUTION",
        "reason": selection.reason,
        "intent": selection.intent,
        "tool": {
            "name": selected.name,
            "server_id": selected.server,
            "score": selected.score,
            "score_margin": selection.score_margin,
        },
        **result,
    }


@app.post("/run_code")
async def run_code(req: RunCodeRequest, request: Request):
    """
    Code Mode: run an agent-written TypeScript/JavaScript script in a Deno
    sandbox. The script is the body of an async function; it reaches tools only
    via `tools.call(...)`, which the gateway policy-checks and audits.

    Script failures return 200 with ok=false and code_failed=true, so the
    caller can fall back to direct calls (fallback="trim").
    """
    request_id = req.task_id

    decision = policy.evaluate("run_code", {
        "caller": req.caller_id,
        "risk_level": req.risk_level,
    })
    _check_policy(decision, request_id)

    approved = False
    if decision.action == "require_approval" or req.risk_level in ("medium", "high"):
        await _maybe_approve(request_id, {"code_snippet": req.code[:200]})
        approved = True

    bridge = _make_sandbox_bridge(request_id, req.risk_level, approved,
                                  caller_id=req.caller_id)
    outcome = await runner.run_code(
        req.code,
        Limits(**req.limits.model_dump()),
        bridge=bridge,
        context=req.context,
    )
    raw_tokens = bridge.usage["raw_tokens"]
    if outcome.ok and raw_tokens:
        token_metrics.record_code(
            raw_tokens, count_tokens({"stdout": outcome.stdout, "result": outcome.result}))

    audit.log("run_code", request_id=request_id, caller=req.caller_id,
              risk_level=req.risk_level,
              status="success" if outcome.ok else "error",
              error_type=outcome.error_type,
              tool_calls=len(outcome.tool_calls),
              latency_ms=outcome.latency_ms, error=outcome.error)
    router.record_outcome(request_id, "code", success=outcome.ok,
                          latency_ms=outcome.latency_ms)

    return {
        "request_id": request_id,
        "mode": "code",
        **outcome.to_dict(),
        "fallback": "trim" if outcome.code_failed else None,
    }


@app.post("/code_stubs")
async def code_stubs(req: FindToolsRequest):
    """
    Return TypeScript declarations for the tools a Code Mode script can call.
    With a query, only the top-ranked tools are included (smaller prompt).
    """
    decision = policy.evaluate("find_tools", {"query": req.query, "caller": "gateway"})
    _check_policy(decision, "code_stubs")

    raw = await pool.find_tools(
        query="",
        tags=req.tags,
        server_ids=req.server_ids or list(pool.servers.keys()),
    )
    specs = load_tool_specs(raw)
    if req.query.strip():
        specs = await run_in_threadpool(_rank_tool_specs, specs, req.query)
    return {
        "tools": [spec.name for spec in specs],
        "stubs": generate_stubs(specs),
    }


@app.post("/route_task")
async def route_task(req: RouteTaskRequest):
    """
    Let the router choose TRIM (direct call) or CODE (sandbox) and execute.

    Policy and approval run BEFORE anything executes, using the same
    per-tool checks as /call_tool (destructive-tool deny, taint, approvals).
    """
    t0 = time.monotonic()
    request_id = req.task_id

    decision = policy.evaluate("route_task", {
        "caller": req.caller_id,
        "risk_level": req.risk_level,
    })
    _check_policy(decision, request_id)

    tool_decision, arg_sources, meta = await check_policy(
        req.server_id, req.tool_name, req.arguments,
        caller=req.caller_id, risk_level=req.risk_level,
    )
    if tool_decision.action == "deny":
        audit.log("route_task", request_id=request_id, server_id=req.server_id,
                  tool_name=req.tool_name, caller=req.caller_id, status="denied",
                  rule_id=tool_decision.rule_id, arg_sources=arg_sources,
                  error=tool_decision.reason)
    _check_policy(tool_decision, request_id)

    if "require_approval" in (decision.action, tool_decision.action):
        await _maybe_approve(request_id, req.model_dump())

    routing = await router.route(
        task_id=request_id,
        description=req.description,
        server_id=req.server_id,
        tool_name=req.tool_name,
        arguments=req.arguments,
        risk_level=req.risk_level,
    )

    raw = routing["result"]
    if routing["execution_mode"] != "code":
        taint.record(req.caller_id, raw, meta.get("source", "internal"))
    # Trim whatever comes back, so a large result never floods the model.
    trimmed = trim_result(
        f"{req.server_id}__{req.tool_name}",
        raw if isinstance(raw, dict) else {"result": raw},
        task=req.description,
    )

    latency_ms = round((time.monotonic() - t0) * 1000, 2)
    audit.log("route_task", request_id=request_id, mode=routing["mode"],
              execution_mode=routing["execution_mode"],
              route_reason=routing.get("route_reason"),
              fallback_from=routing.get("fallback_from"),
              caller=req.caller_id, risk_level=req.risk_level,
              latency_ms=latency_ms)

    return {
        "request_id": request_id,
        "result": trimmed.data,
        "result_id": trimmed.result_id,
        "source": trimmed.source,
        "trimmed_summary": trimmed.summary,
        "mode": routing["mode"],
        "execution_mode": routing["execution_mode"],
        "route_reason": routing.get("route_reason"),
        "fallback_from": routing.get("fallback_from"),
        "latency_ms": latency_ms,
    }


@app.post("/plan_task")
async def plan_task(req: PlanTaskRequest):
    """
    Step 1 of the agent flow: find the top tools for a task and choose a path.

    TRIM → call the returned tools one by one with /call_tool.
    CODE → write a script against the returned TypeScript `stubs` and send
           it to /run_code; if it fails (code_failed), plan again with
           code_failed=true to get the TRIM path.
    """
    decision = policy.evaluate("find_tools", {"query": req.task, "caller": "gateway"})
    _check_policy(decision, "plan_task")

    raw = await pool.find_tools(query="", server_ids=list(pool.servers.keys()))
    specs = load_tool_specs(raw)
    ranked = (
        await run_in_threadpool(_rank_tool_specs, specs, req.task)
        if req.task.strip() else specs
    )
    route = decide_route(req.task, ranked, code_failed=req.code_failed,
                         risk_level=req.risk_level)
    top = ranked[:3]
    audit.log("plan_task", route=route.route, reason=route.reason,
              tools=[t.name for t in top])
    return {
        "route": route.route,
        "reason": route.reason,
        "tools": [
            {
                "name": t.name,
                "server_id": t.server,
                "description": t.description,
                "input_schema": t.params,
                "meta": t.meta,
                "score": t.score,
            }
            for t in top
        ],
        "stubs": generate_stubs(top) if route.route == "CODE" else None,
    }


# ─── Approvals ────────────────────────────────────────────────────────────────

@app.get("/approvals")
async def list_approvals():
    """Pending approval requests and active batch grants (for a reviewer UI)."""
    return {"pending": approval.list_pending(), "batches": approval.list_batches()}


@app.post("/approvals/{task_id}/decision")
async def decide_approval(task_id: str, req: ApprovalDecisionRequest):
    """Approve or deny a pending request (the request is waiting on this)."""
    if not approval.decide(task_id, req.approve):
        raise HTTPException(status_code=404, detail=f"No pending approval {task_id!r}")
    audit.log("approval_decision", request_id=task_id, approved=req.approve)
    return {"task_id": task_id, "approved": req.approve}


@app.post("/approvals/batch")
async def request_batch_approval(req: BatchApprovalRequest):
    """
    Ask a reviewer once for up to `max_calls` calls of one tool, e.g.
    "send 12 reminder emails". Waits for the decision. Pass the returned
    batch_id on each /call_tool; deny rules and the taint check still apply
    to every call.
    """
    decision = policy.evaluate("call_tool", {
        "server_id": req.server_id,
        "tool_name": req.tool_name,
        "caller": req.caller_id,
    })
    _check_policy(decision, "batch")
    batch_id, approved = await approval.request_batch(
        req.caller_id, req.server_id, req.tool_name, req.max_calls, req.reason,
    )
    audit.log("approval_batch", request_id=batch_id, caller=req.caller_id,
              server_id=req.server_id, tool_name=req.tool_name,
              max_calls=req.max_calls, approved=approved)
    if not approved:
        raise HTTPException(status_code=403, detail="Batch approval denied or timed out")
    return {"batch_id": batch_id, "approved": True, "max_calls": req.max_calls}


@app.get("/health")
async def health():
    return {"status": "ok", "servers": list(pool.servers.keys())}


@app.get("/metrics")
async def metrics():
    """Token savings (TRIM and CODE), per-path success rates, and audit stats."""
    return {
        "tokens": token_metrics.snapshot(),
        "routes": router.stats() if "router" in globals() else {},
        "events": audit.stats(),
    }


@app.get("/audit/recent")
async def recent_audit(limit: int = 50):
    return {"entries": audit.recent(limit)}


@app.get("/expand/{result_id}")
async def expand_result(result_id: str, fields: str = "", page: int = 1):
    """Return full or paginated data retained by the result trimmer."""
    field_list = [field.strip() for field in fields.split(",") if field.strip()]
    try:
        return expand(result_id, fields=field_list or None, page=page)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


if __name__ == "__main__":
    uvicorn.run("gateway.server:app", host="0.0.0.0", port=8000, reload=True)
