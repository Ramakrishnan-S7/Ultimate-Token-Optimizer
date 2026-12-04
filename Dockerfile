# syntax=docker/dockerfile:1
# ─────────────────────────────────────────────────────────────────────────────
# MCP Adaptive Gateway: Python gateway + Deno (Code Mode sandbox) + MCP servers.
#
#   docker compose up --build -d                 # gateway on http://localhost:8000
#   docker compose exec gateway python demo.py   # run the demo inside it
# ─────────────────────────────────────────────────────────────────────────────

# Official Deno binary, pinned to the version Code Mode was tested with.
FROM docker.io/denoland/deno:bin-2.5.6 AS deno

FROM docker.io/library/python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DENO_NO_UPDATE_CHECK=1 \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken

COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app
COPY docker/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt
# Fetch the tokenizer at build time, so token counts work in the read-only,
# offline container (o200k_base is the gpt-4o / gpt-4o-mini tokenizer).
RUN python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"

COPY . /app

# Run as an unprivileged user. /data holds everything the app writes.
RUN useradd --create-home --uid 10001 gateway \
    && mkdir -p /data \
    && chown gateway:gateway /data
USER gateway

ENV MCP_SERVERS_CONFIG=gateway/servers.real.yaml \
    TOOL_RETRIEVAL_MODE=bm25 \
    AUDIT_LOG_PATH=/data/audit.log \
    COMPANY_DB=/data/company.db \
    OUTBOX_PATH=/data/outbox.jsonl \
    DENO_PATH=/usr/local/bin/deno

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"

CMD ["uvicorn", "gateway.server:app", "--host", "0.0.0.0", "--port", "8000"]
