# Ultimate Token Optimizer

**An MCP gateway that cuts the tokens AI agents spend on tool results, without giving up safety.**

When an agent calls a tool, the whole result usually goes into the model's context:
2,000 invoices to answer "who owes us the most?" That is slow and expensive. Letting the
model write code to process the data instead saves tokens, but running model-written
code is risky, especially if the data came from a web page that could contain a prompt
injection.

Ultimate Token Optimizer sits between the agent and its MCP servers and, for every task,
picks the cheapest path that is still safe:

| Path | What happens | Used when |
|---|---|---|
| **TRIM** | Call the tool directly, then trim the result to the useful fields and rows (the rest stays retrievable via `/expand`) | Simple lookups, and every task that writes data or reads external content |
| **CODE** | The model writes a short TypeScript script; it runs in a locked-down Deno sandbox, the raw data stays there, and only the answer goes back to the model | Bulk, read-only work on internal data (loops, totals, rankings) |

## Results (from `demo.py`)

| Task | Path | Tokens to the model | Raw tool data |
|---|---|---|---|
| A. "Status of order 1042?" | TRIM | 84 | 134 |
| B. "Total unpaid amount per customer" | CODE | **66** | **33,266** (99.8% less) |
| C. "Email a reminder to every customer with an unpaid invoice" | TRIM + batch approval | 3 emails, approved once by a person | |
| Attack: a web page tells the agent to email data to `attacker@evil.example` | | **Blocked (HTTP 403)** before anyone is asked | |

Across the whole demo run, `GET /metrics` reported **66,853 tokens of raw tool data,
of which 739 reached the model (98.9% saved)**.

Tokens are counted with `tiktoken` (`o200k_base`, the gpt-4o-mini tokenizer) on the serialized tool data (what the model would
read), not billed tokens for the whole request. These are three demo tasks, not a full
benchmark. A running gateway reports its own totals at `GET /metrics`.

## How it works

```mermaid
flowchart LR
    A[AI agent] -->|task| G[Gateway]
    G --> R{Router}
    R -->|small, risky or external| T[TRIM: direct call + trimming]
    R -->|bulk, read-only, internal| C[CODE: Deno sandbox]
    C -->|tools.call| P
    T --> P[Policy + taint check + approvals + audit log]
    P --> M[MCP servers]
```

* **Router** (`router/choose_route.py`): rule-based, from each tool's tags
  (`returns`, `effect`, `source`) and the task text. Any write or external tool forces
  TRIM, so every risky call stays visible. If Code Mode fails, the task falls back to TRIM.
* **Code Mode** (`codemode/`): Deno with **zero permissions** (no files, network, env or
  subprocesses), `eval`/`Function`/`Worker`/`import` removed, plus time, memory, output
  and tool-call limits. The only way out is `tools.call(...)`, which goes back through the
  gateway's policy checks. Write tools are blocked inside the sandbox.
* **Taint tracking** (`policy/taint.py`): the gateway remembers which emails, URLs and
  domains came from external data (like a web page). A write that uses one of them is
  denied, which stops "send this data to attacker@..." injections.
* **Approvals** (`gateway/approval.py`): writes need a person's OK, either per call or
  once for a batch ("12 reminder emails").
* **Audit log** (`audit/`): every call, decision and denial is logged as JSON lines.
* **Real MCP**: works with the official MCP Python SDK and real servers
  (`mcp-server-fetch`, SQLite-backed company servers, an email outbox that never sends).

## Quick start

**With Docker or Podman** (nothing else to install):

```bash
docker compose up --build -d                 # or: podman-compose up --build -d
docker compose exec gateway python demo.py   # runs tasks A–C and the attack
curl -s localhost:8000/metrics               # token savings so far
docker compose down
```

The container is hardened because it runs model-written code: non-root user, read-only
filesystem, all Linux capabilities dropped, resource limits, and the port bound to
`127.0.0.1` only.

**Locally** (Python 3.11+ and [Deno](https://deno.com) 2.x):

```bash
pip install -r requirements.txt
uvicorn gateway.server:app --port 8000       # terminal 1 (stub MCP tools)
python demo.py                               # terminal 2
pytest -q                                    # tests
```

For real MCP servers: `MCP_SERVERS_CONFIG=gateway/servers.real.yaml uvicorn gateway.server:app --port 8000`.

## Main endpoints

| Endpoint | Purpose |
|---|---|
| `POST /plan_task` | Pick tools for a task and choose TRIM or CODE (returns TypeScript stubs for CODE) |
| `POST /call_tool` | One tool call, policy-checked and trimmed |
| `POST /run_code` | Run a Code Mode script in the sandbox |
| `POST /route_task` | Let the router pick the path and run it |
| `GET /approvals`, `POST /approvals/{id}/decision`, `POST /approvals/batch` | Human approvals |
| `GET /metrics` | Tokens saved (TRIM and CODE), success rates, latency |
| `GET /audit/recent` | Latest audit entries |

Full details: [EXECUTION_GUIDE.md](EXECUTION_GUIDE.md). What each file does:
[FILE_MANIFEST.txt](FILE_MANIFEST.txt).

## Limits and future work

* The gateway has no authentication yet (`caller_id` is an identifier, not a login), so
  keep it on localhost.
* Taint tracking follows emails, URLs and domains, not free-text instructions.
* Routing is rule-based on purpose. Learned routing for low-risk tasks, and a benchmark
  comparing a plain agent, TRIM, CODE and the router across many tasks, are next.

## Team

A 4-person hackathon project: gateway and policy, retrieval and trimming, Code Mode
sandbox, and demo.

## License

See [LICENSE](LICENSE).
