"""
gateway/mcp_pool.py
-------------------
Manages a pool of connections to MCP servers defined in servers.yaml.
Provides async find_tools and call_tool that fan-out / target specific servers.

Two modes (top-level `mode:` in the config, or the MCP_MODE env var):
  stub – synthetic tools and data (default; used by tests and offline demos)
  real – starts each server's `command` and speaks real MCP over stdio using
         the official `mcp` SDK (see gateway/servers.real.yaml)
"""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import shutil
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from gateway.demo_data import DEMO_TOOLS, HANDLERS as DEMO_HANDLERS


@dataclass
class MCPServer:
    id: str
    url: str
    transport: str = "stdio"      # stdio | sse | websocket
    env: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)
    connected: bool = False
    _tools_cache: list[dict] = field(default_factory=list, repr=False)
    _session: Any = field(default=None, repr=False)


class MCPConnectionPool:
    """
    Async pool of MCP server connections (stub or real, see module docstring).
    """

    def __init__(self, config_path: str):
        with open(config_path) as f:
            cfg = yaml.safe_load(f)

        self.mode = os.getenv("MCP_MODE") or cfg.get("mode", "stub")
        if self.mode not in ("stub", "real"):
            raise ValueError("MCP mode must be 'stub' or 'real'")
        self._stack: AsyncExitStack | None = None

        self.servers: dict[str, MCPServer] = {}
        for entry in cfg.get("servers", []):
            srv = MCPServer(
                id=entry["id"],
                url=entry.get("url", ""),
                transport=entry.get("transport", "stdio"),
                env=entry.get("env", {}),
                tags=entry.get("tags", []),
                command=list(entry.get("command", [])),
            )
            self.servers[srv.id] = srv

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def connect_all(self):
        if self.mode == "real":
            # Connect one by one in this task: the SDK's stdio contexts must be
            # closed by the same task that opened them (see disconnect_all).
            self._stack = AsyncExitStack()
            await self._stack.__aenter__()
            for srv in self.servers.values():
                await self._connect_real(srv)
            return
        await asyncio.gather(*(self._connect(s) for s in self.servers.values()))

    async def disconnect_all(self):
        for srv in self.servers.values():
            srv.connected = False
            srv._session = None
        if self._stack is not None:
            stack, self._stack = self._stack, None
            try:
                await stack.aclose()
            except Exception as exc:  # noqa: BLE001
                print(f"[pool] error while closing MCP servers: {exc}")

    async def _connect_real(self, srv: MCPServer) -> None:
        """Start the server process and do the MCP handshake over stdio."""
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        if not srv.command:
            print(f"[pool] skipped → {srv.id} (no command in config)")
            return
        command = _resolve_command(srv.command)
        if command is None:
            print(f"[pool] skipped → {srv.id} ({srv.command[0]!r} not installed)")
            return
        params = StdioServerParameters(
            command=command[0],
            args=command[1:],
            env={**os.environ, **{k: str(v) for k, v in srv.env.items()}},
            cwd=str(_REPO_ROOT),
        )
        assert self._stack is not None
        try:
            read, write = await self._stack.enter_async_context(stdio_client(params))
            session = await self._stack.enter_async_context(ClientSession(read, write))
            await asyncio.wait_for(session.initialize(), timeout=60)
            listed = await asyncio.wait_for(session.list_tools(), timeout=30)
        except Exception as exc:  # noqa: BLE001
            print(f"[pool] FAILED → {srv.id}: {exc!r}")
            return

        srv._session = session
        srv._tools_cache = [
            {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": _schema_of(tool),
                "tags": list(srv.tags),
                "server_tags": list(srv.tags),
            }
            for tool in listed.tools
        ]
        srv.connected = True
        print(f"[pool] connected → {srv.id} ({len(srv._tools_cache)} tools, real MCP)")

    async def _connect(self, srv: MCPServer):
        """
        Stub: replace with real MCP handshake.
        Seeds the tool cache with synthetic metadata for demo purposes.
        """
        # Simulate latency of real connection
        await asyncio.sleep(0.01)
        srv.connected = True
        srv._tools_cache = _synthetic_tools(srv.id, srv.tags)
        print(f"[pool] connected → {srv.id} ({len(srv._tools_cache)} tools)")

    # ── Tool discovery ─────────────────────────────────────────────────────

    async def find_tools(
        self,
        query: str = "",
        tags: list[str] = (),
        server_ids: list[str] = (),
    ) -> list[dict]:
        results = []
        targets = [self.servers[sid] for sid in server_ids
                   if sid in self.servers] or list(self.servers.values())

        for srv in targets:
            if not srv.connected:
                continue
            for tool in srv._tools_cache:
                # tag filter
                if tags and not any(t in tool.get("tags", []) for t in tags):
                    continue
                # fuzzy name/description filter
                if query:
                    score = max(
                        difflib.SequenceMatcher(None, query.lower(),
                                                tool["name"].lower()).ratio(),
                        difflib.SequenceMatcher(None, query.lower(),
                                                tool.get("description", "").lower()).ratio(),
                    )
                    if score < 0.3:
                        continue
                results.append({**tool, "server_id": srv.id})

        return results

    # ── Tool execution ────────────────────────────────────────────────────

    async def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        srv = self.servers.get(server_id)
        if srv is None:
            raise ValueError(f"Unknown server: {server_id!r}")
        if not srv.connected:
            raise RuntimeError(f"Server {server_id!r} not connected")
        if not any(tool.get("name") == tool_name for tool in srv._tools_cache):
            raise ValueError(
                f"Tool {tool_name!r} is not registered on server {server_id!r}"
            )

        if srv._session is not None:
            result = await srv._session.call_tool(tool_name, arguments)
            return _decode_result(result)

        # Stub: simulate execution latency + return synthetic result
        await asyncio.sleep(0.05)
        return _synthetic_result(tool_name, arguments)


# ── Real-MCP helpers ──────────────────────────────────────────────────────────

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _resolve_command(command: list[str]) -> list[str] | None:
    """Use this interpreter for `python` commands; check other programs exist."""
    head, rest = command[0], command[1:]
    if head in ("python", "python3", "py"):
        return [sys.executable, *rest]
    found = shutil.which(head)
    return [found, *rest] if found else None


def _schema_of(tool: Any) -> dict:
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}
    return dict(schema) if isinstance(schema, dict) else {}


def _decode_result(result: Any) -> Any:
    """Turn an MCP CallToolResult into plain data for the gateway."""
    texts = [
        getattr(block, "text", "")
        for block in (getattr(result, "content", None) or [])
        if getattr(block, "type", "") == "text"
    ]
    text = "\n".join(t for t in texts if t)
    is_error = getattr(result, "is_error", None) or getattr(result, "isError", False)
    if is_error:
        raise RuntimeError(text or "MCP tool returned an error")

    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        # SDKs wrap non-object return values as {"result": ...}
        if set(structured) == {"result"} and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    if text:
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {"result": parsed}
        except ValueError:
            return {"text": text}
    return {"result": None}


# ── Helpers / stubs ───────────────────────────────────────────────────────────

def _synthetic_tools(server_id: str, tags: list[str]) -> list[dict]:
    base = {
        "web_search": [{
            "name": "search_web",
            "description": "Search the web and return top results",
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search terms or a question to look up",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "tags": ["search", "read"],
            "avg_latency_ms": 400,
            "avg_tokens_in": 50,
            "avg_tokens_out": 300,
        }],
        "filesystem": [{
            "name": "read_file",
            "description": "Read a file from the filesystem",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path of the file to read",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "tags": ["filesystem", "read"],
            "avg_latency_ms": 20,
            "avg_tokens_in": 30,
            "avg_tokens_out": 1000,
        }, {
            "name": "write_file",
            "description": "Write content to a file",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path of the file to write",
                    },
                    "content": {
                        "type": "string",
                        "description": "Text content to write",
                    },
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            "tags": ["filesystem", "write"],
            "avg_latency_ms": 25,
            "avg_tokens_in": 1050,
            "avg_tokens_out": 10,
        }],
        "database": [{
            "name": "run_query",
            "description": "Execute a SQL query and return results",
            "input_schema": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "SQL statement to execute",
                    },
                },
                "required": ["sql"],
                "additionalProperties": False,
            },
            "tags": ["database", "read"],
            "avg_latency_ms": 150,
            "avg_tokens_in": 100,
            "avg_tokens_out": 2000,
        }],
        "communication": [{
            "name": "send_email",
            "description": "Send an email to a recipient",
            "input_schema": {
                "type": "object",
                "properties": {
                    "to": {
                        "type": "string",
                        "format": "email",
                        "description": "Recipient email address",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject",
                    },
                    "body": {
                        "type": "string",
                        "description": "Email body",
                    },
                },
                "required": ["to", "subject", "body"],
                "additionalProperties": False,
            },
            "tags": ["communication", "write"],
            "avg_latency_ms": 200,
            "avg_tokens_in": 200,
            "avg_tokens_out": 20,
        }],
    }
    tools = base.get(server_id, []) + DEMO_TOOLS.get(server_id, [])
    return [
        {**tool, "server_tags": tags}
        for tool in tools
    ]


def _synthetic_result(tool_name: str, arguments: dict) -> dict:
    handler = DEMO_HANDLERS.get(tool_name)
    if handler is not None:
        return handler(arguments)
    return {
        "tool": tool_name,
        "arguments": arguments,
        "output": f"[stub] {tool_name} executed successfully",
        "result_size_bytes": 256,
    }
