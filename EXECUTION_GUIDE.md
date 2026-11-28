# MCP Adaptive Gateway — Full Execution Guide

## What This Project Is

A **gateway + learned routing policy** for MCP (Model Context Protocol) tool calls.

The core research question: *given a task, should the system call an MCP tool directly (low latency, tight audit) or execute generated Python code that orchestrates the call (flexible, handles chaining and large results)?*

Existing systems use static heuristics (token thresholds, per-server flags).  
This project introduces **four contributions**:

| # | Contribution | Files |
|---|---|---|
| ① | Learned / adaptive routing (LogisticRegression, online retraining) | `router/adaptive.py`, `router/feature_extractor.py` |
| ② | Empirical cost–latency–accuracy crossover model | `router/tradeoff_model.py` |
| ③ | Cache + compression integrated into the mode decision | `router/adaptive.py` (cache layer) |
| ④ | Safety-aware routing (risk level overrides ML) | `policy/engine.py`, `router/adaptive.py` |

---

## Directory Structure

```
mcp_gateway/
├── gateway/
│   ├── server.py          FastAPI app — four endpoints
│   ├── mcp_pool.py        Async MCP server connection pool
│   ├── approval.py        Human-in-the-loop approval hook
│   ├── servers.yaml       MCP server declarations
│   └── __init__.py
├── router/
│   ├── adaptive.py        AdaptiveRouter — the main routing engine
│   ├── feature_extractor.py  8-dim feature vector builder
│   ├── code_runner.py     Sandboxed Python executor
│   ├── tradeoff_model.py  Cost/latency/accuracy empirical model
│   └── __init__.py
├── policy/
│   ├── engine.py          YAML-driven policy rule evaluator
│   ├── policy.yaml        Security rules (edit without code changes)
│   └── __init__.py
├── audit/
│   ├── logger.py          Append-only JSONL audit log
│   └── __init__.py
├── agents/
│   ├── demo_agent.py      OpenAI Agents SDK demo
│   └── __init__.py
├── tests/
│   ├── test_gateway.py    Pytest suite (5 test classes)
│   └── __init__.py
├── FILE_MANIFEST.txt      What every file does (plain text)
├── EXECUTION_GUIDE.md     This file
└── requirements.txt
```

---

## Prerequisites

- Python 3.11+
- pip

```bash
cd mcp_gateway
pip install -r requirements.txt
```

> **scikit-learn** is optional. Without it the router uses heuristics only.  
> **openai** is only required to run the demo agent.

---

## Running the Gateway

```bash
cd mcp_gateway
uvicorn gateway.server:app --host 0.0.0.0 --port 8000 --reload
```

Expected startup output:
```
[pool] connected → web_search (5 tools)
[pool] connected → filesystem (5 tools)
[pool] connected → database (5 tools)
[pool] connected → communication (5 tools)
INFO:     Uvicorn running on http://0.0.0.0:8000
```

---

## Endpoint Reference

### POST /find_tools
Discover tools across MCP servers with optional fuzzy search.

```bash
curl -s -X POST http://localhost:8000/find_tools \
  -H "Content-Type: application/json" \
  -d '{"query": "search", "tags": ["read"]}' | python -m json.tool
```

Request body:
```json
{
  "query": "search",          // fuzzy match against name + description
  "tags":  ["read"],          // AND-filter: tool must have at least one tag
  "server_ids": []            // empty = all servers
}
```

---

### POST /call_tool
Direct tool invocation.  Passes through policy → approval (if needed) → audit.

```bash
curl -s -X POST http://localhost:8000/call_tool \
  -H "Content-Type: application/json" \
  -d '{
    "server_id":  "web_search",
    "tool_name":  "search_web",
    "arguments":  {"query": "MCP adaptive routing"},
    "caller_id":  "alice",
    "risk_level": "low"
  }' | python -m json.tool
```

Response:
```json
{
  "request_id":  "...",
  "result":      { "tool": "search_web", "output": "..." },
  "latency_ms":  52.3,
  "mode":        "direct"
}
```

---

### POST /run_code
Execute sandboxed Python. Use for multi-step logic or large result transforms.

```bash
curl -s -X POST http://localhost:8000/run_code \
  -H "Content-Type: application/json" \
  -d '{
    "code":       "result = sum(range(100))",
    "caller_id":  "alice",
    "risk_level": "low"
  }' | python -m json.tool
```

> **Note:** `anonymous` callers are blocked from `/run_code` by policy.

---

### POST /route_task  ← Key endpoint
Let the adaptive router decide mode automatically.

```bash
curl -s -X POST http://localhost:8000/route_task \
  -H "Content-Type: application/json" \
  -d '{
    "description": "Search the web for MCP papers then save a summary to a file",
    "server_id":   "web_search",
    "tool_name":   "search_web",
    "arguments":   {"query": "MCP adaptive routing 2024"},
    "caller_id":   "alice",
    "risk_level":  "low"
  }' | python -m json.tool
```

Response includes routing decision:
```json
{
  "request_id":       "...",
  "result":           { ... },
  "mode":             "code",
  "routing_features": [2.0, 0.4, 1.0, 0.0, 0.8, 0.9, 0.85, 0.05],
  "latency_ms":       87.4
}
```

The `routing_features` array maps to:
```
[0] estimated_tool_calls = 2.0   (detected "then" in description)
[1] result_size_score    = 0.4
[2] chaining_needed      = 1.0   (keyword "then" detected)
[3] risk_score           = 0.0   (low)
[4] cache_hit_prob       = 0.8
[5] direct_success_rate  = 0.9   (rolling)
[6] code_success_rate    = 0.85  (rolling)
[7] direct_latency_norm  = 0.05
```

---

## Running Tests

```bash
cd mcp_gateway
pytest tests/ -v
```

Expected output:
```
tests/test_gateway.py::TestPolicyEngine::test_deny_delete_tool          PASSED
tests/test_gateway.py::TestPolicyEngine::test_allow_safe_tool           PASSED
tests/test_gateway.py::TestPolicyEngine::test_require_approval_high_risk PASSED
tests/test_gateway.py::TestPolicyEngine::test_glob_matching             PASSED
tests/test_gateway.py::TestFeatureExtractor::test_feature_vector_length  PASSED
tests/test_gateway.py::TestFeatureExtractor::test_high_risk_score       PASSED
tests/test_gateway.py::TestFeatureExtractor::test_chaining_detected     PASSED
tests/test_gateway.py::TestCodeRunner::test_simple_math                 PASSED
tests/test_gateway.py::TestCodeRunner::test_timeout                     PASSED
tests/test_gateway.py::TestCodeRunner::test_blocked_import              PASSED
tests/test_gateway.py::TestTradeoffModel::test_crossover_after_obs      PASSED
tests/test_gateway.py::TestApprovalHook::test_approve_resolves          PASSED
...
```

---

## Running the Demo Agent

```bash
export OPENAI_API_KEY=sk-...
export GATEWAY_URL=http://localhost:8000

# In a separate terminal, start the gateway first
uvicorn gateway.server:app --port 8000

# Then run the agent
python agents/demo_agent.py "Search the web for recent MCP papers and summarise"
```

The agent:
1. Discovers tools from `/find_tools`
2. Uses OpenAI GPT-4o-mini with those tools
3. Routes every tool call through `/route_task`
4. Streams back the final answer

---

## Routing Decision Logic

```
                 ┌─────────────────────┐
   incoming task │  AdaptiveRouter      │
   ─────────────►│  .route()           │
                 └──────────┬──────────┘
                            │
              ┌─────────────▼──────────────┐
              │   1. Cache hit?             │──YES──► return cached result
              └─────────────┬──────────────┘
                            │NO
              ┌─────────────▼──────────────┐
              │   2. Extract features       │
              │   (FeatureExtractor)        │
              └─────────────┬──────────────┘
                            │
              ┌─────────────▼──────────────┐
              │   3. _decide()             │
              │                            │
              │   a) risk_level == "high"? │──YES──► "direct"  (safety override)
              │                            │
              │   b) model trained?        │──YES──► predict_proba > 0.55 → "code"
              │                            │
              │   c) heuristic fallback    │
              │      chaining? → "code"    │
              │      large result? → "code"│
              │      many calls? → "code"  │
              │      else → "direct"       │
              └─────────────┬──────────────┘
                            │
              ┌─────────────▼──────────────┐
              │   4. Execute               │
              │   "direct" → MCPPool       │
              │   "code"   → CodeRunner    │
              └─────────────┬──────────────┘
                            │
              ┌─────────────▼──────────────┐
              │   5. record_outcome()       │
              │   Update RollingStats      │
              │   Add to training buffer   │
              │   Retrain if N%10==0       │
              └────────────────────────────┘
```

---

## Adapting for Production

### Replace stub MCP connections
In `gateway/mcp_pool.py`, replace `_connect()` and `call_tool()` with real MCP SDK calls:

```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def _connect(self, srv: MCPServer):
    params = StdioServerParameters(command=srv.command[0], args=srv.command[1:])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            srv._tools_cache = (await session.list_tools()).tools
            srv._session = session
            srv.connected = True
```

### Replace code sandbox
Swap `CodeRunner._run_sync()` with a gVisor/Firecracker call:

```python
# Example: call a local Firecracker VM API
async def execute(self, code, context=None):
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "http://firecracker-vm:8080/exec",
            json={"code": code, "context": context},
            timeout=self.TIMEOUT,
        )
        return resp.json()
```

### Wire approval to Slack
In `gateway/approval.py`, add a Slack notification in `request()`:

```python
async def request(self, task_id, payload):
    await slack_client.post_message(
        channel="#approvals",
        text=f"Approval needed for task `{task_id}`\n```{payload}```",
    )
    # ... rest of existing logic
```

### Enable TradeoffModel feedback loop
In `router/adaptive.py`, pass token counts from the MCP response into `tradeoff_model.record()`:

```python
self._tradeoff.record(
    features=features,
    mode=mode,
    success=success,
    latency_ms=latency_ms,
    tokens_in=result.get("usage", {}).get("input_tokens", 0),
    tokens_out=result.get("usage", {}).get("output_tokens", 0),
)
```

---

## Extending the Policy

Add rules to `policy/policy.yaml` without restarting the server:

```yaml
# Block a specific caller
- id: block_bad_actor
  match:
    caller: bad_bot
  action: deny
  reason: "Known misbehaving caller"

# Require approval for database writes
- id: approve_db_write
  match:
    operation: call_tool
    server_id: database
    tool_name: ["insert_*", "update_*"]
  action: require_approval
```

Then hot-reload:
```bash
curl -X POST http://localhost:8000/policy/reload
```
(Add a `/policy/reload` endpoint that calls `policy.reload()`.)

---

## Collecting Training Data for the Router

The router self-trains online.  To bootstrap faster, replay historical logs:

```python
import json
from router.feature_extractor import FeatureExtractor
from router.adaptive import AdaptiveRouter

fx = FeatureExtractor()

with open("audit/audit.log") as f:
    for line in f:
        entry = json.loads(line)
        if entry["event"] != "route_task":
            continue
        features = fx.extract(
            description=entry.get("description", ""),
            tool_name=entry.get("tool_name", ""),
            arguments=entry.get("arguments", {}),
            risk_level=entry.get("risk_level", "low"),
            direct_success_rate=0.9,
            code_success_rate=0.85,
            direct_avg_latency=100,
        )
        label = 0 if entry["mode"] == "direct" else 1
        router._training_data.append((features, label))

router._maybe_retrain()
```
