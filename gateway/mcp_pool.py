"""
gateway/mcp_pool.py
-------------------
Manages a pool of connections to MCP servers defined in servers.yaml.
Provides async find_tools and call_tool that fan-out / target specific servers.
"""

from __future__ import annotations

import asyncio
import difflib
from dataclasses import dataclass, field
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
    connected: bool = False
    _tools_cache: list[dict] = field(default_factory=list, repr=False)


class MCPConnectionPool:
    """
    Thin async wrapper around MCP server connections.

    In a real deployment, replace the stub methods with calls to a proper
    MCP client library (e.g. `mcp` Python SDK, or httpx for SSE transport).
    """

    def __init__(self, config_path: str):
        with open(config_path) as f:
            cfg = yaml.safe_load(f)

        self.servers: dict[str, MCPServer] = {}
        for entry in cfg.get("servers", []):
            srv = MCPServer(
                id=entry["id"],
                url=entry.get("url", ""),
                transport=entry.get("transport", "stdio"),
                env=entry.get("env", {}),
                tags=entry.get("tags", []),
            )
            self.servers[srv.id] = srv

    # ── Lifecycle ──────────────────────────────────────────────────────────

    async def connect_all(self):
        await asyncio.gather(*(self._connect(s) for s in self.servers.values()))

    async def disconnect_all(self):
        for srv in self.servers.values():
            srv.connected = False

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

        # Stub: simulate execution latency + return synthetic result
        await asyncio.sleep(0.05)
        return _synthetic_result(tool_name, arguments)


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
