"""
gateway/server.py
-----------------
FastAPI gateway exposing three core endpoints:
  POST /find_tools   – discover available tools across MCP servers
  POST /call_tool    – direct tool invocation (low-latency, high-control)
  POST /run_code     – code-mode execution via sandboxed Python

All requests pass through:
  1. PolicyEngine  – YAML-driven allow/deny/require-approval rules
  2. AdaptiveRouter – decides direct vs code-mode per task
  3. ApprovalHook  – human-in-the-loop for risky ops
  4. AuditLog      – append-only structured log
"""

from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from gateway.mcp_pool import MCPConnectionPool
from gateway.approval import ApprovalHook
from audit.logger import AuditLogger
from policy.engine import PolicyEngine, PolicyDecision
from router.adaptive import AdaptiveRouter
from router.code_runner import CodeRunner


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


# ─── App lifecycle ────────────────────────────────────────────────────────────

pool: MCPConnectionPool
policy: PolicyEngine
router: AdaptiveRouter
approval: ApprovalHook
audit: AuditLogger
runner: CodeRunner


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


async def _maybe_approve(risk_level: str, task_id: str, payload: dict) -> None:
    if risk_level == "high":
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
        query=req.query,
        tags=req.tags,
        server_ids=req.server_ids or list(pool.servers.keys()),
    )

    latency_ms = round((time.monotonic() - t0) * 1000, 2)
    audit.log("find_tools", request_id=request_id, latency_ms=latency_ms,
              result_count=len(tools))

    return {"request_id": request_id, "tools": tools, "latency_ms": latency_ms}


@app.post("/call_tool")
async def call_tool(req: CallToolRequest, request: Request):
    """Direct tool invocation – passes through policy, approval, and audit."""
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
        await _maybe_approve(req.risk_level, request_id, req.model_dump())

    try:
        result = await pool.call_tool(req.server_id, req.tool_name, req.arguments)
        status = "success"
        error = None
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
    return {"request_id": request_id, "result": result, "latency_ms": latency_ms,
            "mode": "direct"}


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
        await _maybe_approve(req.risk_level, request_id, {"code_snippet": req.code[:200]})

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
        await _maybe_approve(req.risk_level, request_id, req.model_dump())

    latency_ms = round((time.monotonic() - t0) * 1000, 2)
    audit.log("route_task", request_id=request_id, mode=routing["mode"],
              caller=req.caller_id, risk_level=req.risk_level,
              latency_ms=latency_ms)

    return {
        "request_id": request_id,
        "result": routing["result"],
        "mode": routing["mode"],
        "routing_features": routing["features"],
        "latency_ms": latency_ms,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "servers": list(pool.servers.keys())}


@app.get("/audit/recent")
async def recent_audit(limit: int = 50):
    return {"entries": audit.recent(limit)}


if __name__ == "__main__":
    uvicorn.run("gateway.server:app", host="0.0.0.0", port=8000, reload=True)
