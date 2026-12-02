"""
gateway/server.py
-----------------
FastAPI gateway exposing tool discovery and execution endpoints:
  POST /find_tools   – discover available tools across MCP servers
  POST /execute_request – deterministic tool selection and routine execution
  POST /call_tool    – direct tool invocation (low-latency, high-control)
  POST /run_code     – code-mode execution via sandboxed Python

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
from audit.logger import AuditLogger
from policy.engine import PolicyEngine, PolicyDecision
from router.adaptive import AdaptiveRouter
from router.code_runner import CodeRunner
from retrieval.argument_processor import ArgumentProcessor
from retrieval.decision import ToolDecisionEngine
from retrieval.models import ToolSpec
from retrieval.reranker import make_cross_encoder_reranker
from retrieval.tool_index import HybridIndex, build_index
from retrieval.tool_specs import load_tool_specs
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

class RunCodeRequest(BaseModel):
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    code: str
    context: dict[str, Any] = Field(default_factory=dict)
    caller_id: str = "anonymous"
    risk_level: str = "low"

class RouteTaskRequest(BaseModel):
    """Let the router decide mode automatically."""
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    description: str
    server_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    caller_id: str = "anonymous"
    risk_level: str = "low"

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
runner: CodeRunner
MCP_TOOL_TIMEOUT_SECONDS = float(os.getenv("MCP_TOOL_TIMEOUT_SECONDS", "30"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool, policy, router, approval, audit, runner
    audit   = AuditLogger()
    policy  = PolicyEngine("policy/policy.yaml")
    pool    = MCPConnectionPool("gateway/servers.yaml")
    runner  = CodeRunner()
    approval = ApprovalHook()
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

    decision = policy.evaluate("call_tool", {
        "server_id": req.server_id,
        "tool_name": req.tool_name,
        "caller": req.caller_id,
        "risk_level": req.risk_level,
    })
    _check_policy(decision, request_id)

    if decision.action == "require_approval":
        await _maybe_approve(request_id, req.model_dump())

    try:
        result = await asyncio.wait_for(
            pool.call_tool(req.server_id, req.tool_name, req.arguments),
            timeout=MCP_TOOL_TIMEOUT_SECONDS,
        )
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
    """Execute code in sandbox – useful for chaining tool calls or heavy transforms."""
    t0 = time.monotonic()
    request_id = req.task_id

    decision = policy.evaluate("run_code", {
        "caller": req.caller_id,
        "risk_level": req.risk_level,
    })
    _check_policy(decision, request_id)

    if req.risk_level in ("medium", "high"):
        await _maybe_approve(request_id, {"code_snippet": req.code[:200]})

    try:
        result = await runner.execute(req.code, context=req.context)
        status = "success"
        error = None
    except Exception as exc:
        result = None
        status = "error"
        error = str(exc)

    latency_ms = round((time.monotonic() - t0) * 1000, 2)
    audit.log("run_code", request_id=request_id, caller=req.caller_id,
              risk_level=req.risk_level, status=status,
              latency_ms=latency_ms, error=error)

    if status == "error":
        raise HTTPException(status_code=500, detail=error)

    router.record_outcome(request_id, "code", success=True, latency_ms=latency_ms)
    return {"request_id": request_id, "result": result, "latency_ms": latency_ms,
            "mode": "code"}


@app.post("/route_task")
async def route_task(req: RouteTaskRequest):
    """
    Let the AdaptiveRouter decide mode (direct vs code) and execute.
    Returns result plus the routing decision and feature vector used.
    """
    t0 = time.monotonic()
    request_id = req.task_id

    decision = policy.evaluate("route_task", {
        "caller": req.caller_id,
        "risk_level": req.risk_level,
    })
    _check_policy(decision, request_id)

    routing = await router.route(
        task_id=request_id,
        description=req.description,
        server_id=req.server_id,
        tool_name=req.tool_name,
        arguments=req.arguments,
        risk_level=req.risk_level,
    )

    if routing["requires_approval"]:
        await _maybe_approve(request_id, req.model_dump())

    result = routing["result"]
    trimmed = None
    if routing["mode"] == "trim":
        trimmed = trim_result(
            f"{req.server_id}__{req.tool_name}",
            result,
            task=req.description,
        )
        result = trimmed.data

    latency_ms = round((time.monotonic() - t0) * 1000, 2)
    audit.log("route_task", request_id=request_id, mode=routing["mode"],
              execution_mode=routing["execution_mode"],
              caller=req.caller_id, risk_level=req.risk_level,
              latency_ms=latency_ms)

    return {
        "request_id": request_id,
        "result": result,
        "result_id": trimmed.result_id if trimmed is not None else None,
        "source": trimmed.source if trimmed is not None else "internal",
        "trimmed_summary": trimmed.summary if trimmed is not None else None,
        "mode": routing["mode"],
        "execution_mode": routing["execution_mode"],
        "routing_features": routing["features"],
        "latency_ms": latency_ms,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "servers": list(pool.servers.keys())}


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
