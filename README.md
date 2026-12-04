# Ultimate Token Optimizer

**A safety-aware MCP gateway that reduces AI agent tool-result tokens through adaptive routing, intelligent result trimming, and sandboxed code execution.**

Ultimate Token Optimizer sits between AI agents and MCP servers. Instead of sending entire tool responses to an AI model, it selects an execution path designed to reduce unnecessary context while preserving the information needed to complete a task.

Large tool responses can consume substantial context. For example, retrieving thousands of invoices to calculate outstanding amounts is inefficient when only an aggregate result is required.

Ultimate Token Optimizer addresses this through two execution strategies:

| Strategy | Description | Suitable for |
|---|---|---|
| **TRIM** | Executes an MCP tool directly and removes irrelevant fields and data while retaining the useful result. Full results remain retrievable through `/expand`. | Lookups, sensitive operations, and external data |
| **CODE** | Executes agent-authored TypeScript inside an isolated Deno sandbox. Tool access is mediated by the gateway. | Bulk, read-only processing and data aggregation |

An adaptive router selects the execution path using tool metadata, task characteristics, and safety constraints. If Code Mode fails, the router can fall back to direct execution.

---

## Key Features

- **Adaptive Routing:** Selects between TRIM and CODE execution paths.
- **Intelligent Result Trimming:** Reduces unnecessary fields and records in MCP responses.
- **Sandboxed Code Execution:** Runs TypeScript using Deno with restricted permissions and resource limits.
- **MCP Integration:** Connects to multiple real MCP servers.
- **Tool Discovery and Retrieval:** Supports BM25 and optional hybrid/cascade retrieval.
- **Policy Enforcement:** Applies allow, deny, and approval rules.
- **Taint Tracking:** Tracks externally sourced identifiers to help prevent unsafe data flows.
- **Human-in-the-Loop Approval:** Supports individual and batch approvals for sensitive operations.
- **Audit Logging:** Records execution decisions and security events.
- **Benchmark Framework:** Compares Baseline, TRIM, CODE, and Ultimate Optimizer.
- **Metrics Dashboard:** Displays benchmark comparisons, token reduction, latency, correctness, and task-level results.

---

## Architecture

```mermaid
flowchart TD
    A[AI Agent / Client] --> B[FastAPI Gateway]
    B --> C[Tool Discovery and Retrieval]
    C --> D[Adaptive Router]
    D --> E{Execution Strategy}
    E -->|Direct| F[TRIM]
    E -->|Sandboxed execution| G[CODE]
    F --> H[Policy and Taint Checks]
    G --> I[Deno Sandbox]
    I --> H
    H --> J[Approval Hook]
    J --> K[MCP Connection Pool]
    K --> L[Billing MCP]
    K --> M[Orders MCP]
    K --> N[CRM MCP]
    K --> O[Inventory MCP]
    K --> P[Communication MCP]
    K --> Q[Web Fetch MCP]
    F --> R[Trimmed Result]
    G --> R
    R --> A
```

### Core Components

| Component | Responsibility |
|---|---|
| `gateway/` | FastAPI gateway, MCP connections, API endpoints, and lifecycle management |
| `router/` | Adaptive routing and execution-path selection |
| `trimming/` | Result projection, token counting, and result retention |
| `codemode/` | Deno sandbox, execution harness, and TypeScript tool declarations |
| `policy/` | Policy enforcement and taint tracking |
| `retrieval/` | Tool specifications, indexing, ranking, and argument validation |
| `audit/` | Structured execution and security event logging |
| `demo_servers/` | Company MCP server implementations |
| `agents/` | Demo agent and gateway integration |
| `benchmark/` | Benchmark tasks, normalization, runner, schema, and results |
| `dashboard/` | Web-based benchmark analytics dashboard |
| `tests/` | Automated unit and integration tests |

---

## MCP Server Integration

The project integrates company-specific MCP servers and a web-fetch server.

| MCP Server | Tools |
|---|---:|
| Billing | 7 |
| Orders | 7 |
| CRM | 8 |
| Communication | 4 |
| Inventory | 8 |
| Web Fetch | 1 |
| **Total** | **35** |

The company servers provide operations for invoice management, order tracking, customer information, communication workflows, and inventory management.

The filesystem MCP server is optional and is not included in the current working configuration.

---

## Security Architecture

### Deno Sandbox

Code Mode executes TypeScript using Deno with restricted permissions.

Security controls include:

- No filesystem, network, environment-variable, or subprocess permissions.
- Restricted execution environment.
- Removal of dangerous execution capabilities.
- Execution timeout.
- Memory limits.
- Maximum tool-call limits.
- Maximum output size.
- Gateway-mediated tool access.

### Policy Engine

The YAML-based policy engine evaluates operations using configured allow, deny, and approval rules.

### Taint Tracking

The gateway tracks externally sourced identifiers such as emails, URLs, and domains. This helps prevent untrusted external data from being used in sensitive write operations.

### Human Approval

Medium- and high-risk operations can require explicit approval. Batch approvals allow multiple operations of the same tool to be approved together.

### Audit Logging

Execution events and policy decisions are recorded as structured JSON lines.

---

## Benchmark Evaluation

A benchmark framework was developed to compare four execution modes using the same tasks and expected outputs.

### Evaluation Modes

| Mode | Description |
|---|---|
| Baseline | Direct MCP invocation returning the raw result |
| TRIM | Direct MCP invocation followed by result trimming |
| CODE | MCP invocation through the Deno sandbox |
| Ultimate Optimizer | Adaptive routing followed by the gateway's result handling |

The benchmark contains **24 deterministic tasks** distributed across four domains:

| Domain | Tasks |
|---|---:|
| Billing | 6 |
| Orders | 6 |
| CRM | 6 |
| Inventory | 6 |
| **Total** | **24** |

Each task is executed in all four modes, resulting in 96 benchmark executions.

### Latest Benchmark Results

Run ID: `c35dbab0-c9d3-4355-b805-78be55e6cccf`

| Metric | Baseline | TRIM | CODE | Ultimate Optimizer |
|---|---:|---:|---:|---:|
| Correctness | 100% | 100% | 100% | 100% |
| Average latency | 4.56 ms | 20.38 ms | 43.05 ms | 45.58 ms |
| Average token reduction | 0% | 45.69% | 0% | 45.69% |
| Successful tasks | 24/24 | 24/24 | 24/24 | 24/24 |

### Key Observations

- All four modes successfully completed all 24 benchmark tasks.
- TRIM achieved an average serialized tool-result token reduction of 45.69%.
- Ultimate Optimizer achieved the same average reduction while using its adaptive execution path.
- CODE successfully executed sandboxed MCP calls, but the current benchmark CODE script returns the raw result without additional aggregation or transformation.
- Baseline had the lowest measured latency, while routing and sandbox execution introduced additional overhead.

**Measurement note:** Token counts represent serialized MCP tool-result tokens, measured using the project's token-counting utility. They are not actual billed LLM input-token measurements. Latency values are from the initial single-pass benchmark and should not be interpreted as statistically averaged production performance.

---

## Metrics Dashboard

The project includes a web dashboard for examining saved benchmark results.

Features include:

- Benchmark run selection.
- Token reduction comparison across all four modes.
- Average latency comparison.
- Correctness and execution success metrics.
- Domain-level performance breakdown.
- Individual task execution details.
- Historical benchmark run selection.

The dashboard reads actual JSON and JSONL benchmark outputs from `benchmark/results/`.

### Live Deployment

The project is deployed on Render. The hosted instance may take around 50 seconds or more to wake after a period of inactivity because it uses a free web-service instance.

- **Project Portal:** https://ultimate-token-optimizer.onrender.com/
- **Benchmark Dashboard:** https://ultimate-token-optimizer.onrender.com/dashboard
- **Interactive API Documentation:** https://ultimate-token-optimizer.onrender.com/docs
- **System Health:** https://ultimate-token-optimizer.onrender.com/health

### Project Screenshots

#### 1. Project Landing Page

The central portal links to the benchmark dashboard, API documentation, source repository, and system health endpoint.

![Ultimate Token Optimizer landing page](screenshots/landing-page.webp)

#### 2. Benchmark Dashboard — Overview

Shows the selected benchmark run, token reduction, correctness, successful executions, latency, and optimization-mode comparison.

![Benchmark dashboard overview](screenshots/benchmark-dashboard-overview.webp)

#### 3. Benchmark Dashboard — Detailed Results

Shows token reduction and latency comparisons, domain-level performance, and individual task execution records.

![Benchmark dashboard detailed results](screenshots/benchmark-dashboard-details.webp)

#### 4. API Documentation — Endpoints

Interactive Swagger UI for exploring the gateway's tool discovery, execution, routing, approval, health, metrics, and audit endpoints.

![API documentation endpoints](screenshots/api-documentation-endpoints.webp)

#### 5. API Documentation — Schemas

The API documentation also exposes request and response schemas used by the gateway.

![API documentation schemas](screenshots/api-documentation-schemas.webp)

### Local Dashboard

For local development, start the dashboard using Docker Compose and access:

`http://localhost:8002`

The local services remain available separately:

- Gateway: `http://localhost:8000`
- Benchmark gateway: `http://localhost:8001`
- Dashboard: `http://localhost:8002`

---

## Quick Start

### Requirements

- Docker Desktop or Docker Engine
- Docker Compose

### Start Services

```bash
docker compose up --build -d
```

This starts:

- Main MCP gateway
- Isolated benchmark gateway
- Benchmark dashboard

### Run the Demo

```bash
docker compose exec gateway python demo.py
```

### Access API Documentation

Open:

`http://localhost:8000/docs`

### Access Dashboard

Open:

`http://localhost:8002`

### Check Gateway Health

```bash
curl http://localhost:8000/health
```

### View Runtime Metrics

```bash
curl http://localhost:8000/metrics
```

---

## Running the Benchmark

The benchmark uses an isolated gateway and database so benchmark operations do not interfere with the main development gateway.

From the repository root, run:

```powershell
docker compose run --rm --no-deps `
  -v "${PWD}/benchmark:/app/benchmark" `
  -v "${PWD}/trimming:/app/trimming" `
  benchmark python -m benchmark.runner
```

Run a single mode:

```powershell
docker compose run --rm --no-deps `
  -v "${PWD}/benchmark:/app/benchmark" `
  -v "${PWD}/trimming:/app/trimming" `
  benchmark python -m benchmark.runner --mode trim
```

Available modes:

- `baseline`
- `trim`
- `code`
- `optimizer`

Run one task:

```powershell
docker compose run --rm --no-deps `
  -v "${PWD}/benchmark:/app/benchmark" `
  -v "${PWD}/trimming:/app/trimming" `
  benchmark python -m benchmark.runner --task billing_001
```

Results are stored in:

```text
benchmark/
├── tasks.json
├── schema.json
├── normalizers.py
├── runner.py
└── results/
    ├── <run-id>.jsonl
    └── <run-id>_summary.json
```

The JSONL file stores individual execution records, while the summary JSON stores aggregated metrics for each execution mode.

The dashboard reads these saved files directly.

---

## API Endpoints

| Endpoint | Method | Purpose |
|---|---|---|
| `/find_tools` | POST | Discover tools across MCP servers |
| `/execute_request` | POST | Deterministic tool selection and execution |
| `/call_tool` | POST | Direct MCP tool invocation with policy checks and trimming |
| `/run_code` | POST | Execute a TypeScript script in the Deno sandbox |
| `/code_stubs` | POST | Generate TypeScript tool declarations |
| `/route_task` | POST | Adaptive execution-path selection |
| `/plan_task` | POST | Retrieve tools and plan execution |
| `/approvals` | GET | View pending approvals |
| `/approvals/{task_id}/decision` | POST | Approve or deny an operation |
| `/approvals/batch` | POST | Request batch approval |
| `/metrics` | GET | View runtime token and routing metrics |
| `/audit/recent` | GET | Retrieve recent audit events |
| `/expand/{result_id}` | GET | Retrieve retained result data |
| `/health` | GET | Gateway health check |

---

## Testing

Run the test suite inside the gateway container:

```bash
docker compose exec gateway python -m pytest tests/ -v
```

The company MCP integration tests can be executed separately:

```bash
docker compose exec gateway python -m pytest tests/test_company_servers.py -v
```

The completed integration and regression test run reported **130 passing tests**.

---

## Security and Deployment Considerations

- The Docker containers run as an unprivileged user.
- Container root filesystems are read-only.
- Linux capabilities are dropped.
- Resource limits are configured.
- Services are bound to localhost in the development configuration.
- Benchmark data uses a separate Docker volume from the main gateway.

The gateway currently does not provide user authentication. `caller_id` is an identifier, not an authenticated identity. Keep the development deployment restricted to trusted local access.

---

## Future Improvements

- More advanced adaptive routing and routing evaluation.
- Multi-step sandboxed data transformations.
- Repeated benchmark trials and statistical latency analysis.
- Expanded benchmark datasets and additional MCP domains.
- Cost estimation using configurable model pricing and measured API usage.
- Authentication and production deployment controls.
- Improved dashboard filtering and visualization.

---

## Team

A four-person hackathon project covering gateway and policy, retrieval and trimming, Code Mode sandboxing, and demonstration.

## License

See [LICENSE](LICENSE).
