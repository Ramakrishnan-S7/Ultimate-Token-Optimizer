"""
agents/demo_agent.py
--------------------
Demo agent built with the OpenAI Agents SDK that uses the MCP Adaptive Gateway
as its tool backend.

The agent:
  1. Calls GET /find_tools to discover what tools are available.
  2. Wraps each discovered tool as an OpenAI function-call tool.
  3. On tool_call events, routes execution via POST /route_task
     so the adaptive router can pick direct vs code mode.

Run:
  export OPENAI_API_KEY=sk-...
  export GATEWAY_URL=http://localhost:8000
  python agents/demo_agent.py "Search the web for recent MCP papers"

Requires:
  pip install openai httpx
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import httpx

try:
    from openai import AsyncOpenAI
    from openai.types.chat import ChatCompletionToolParam
except ImportError:
    print("openai package not installed; run: pip install openai httpx")
    sys.exit(1)

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://localhost:8000")
MODEL       = "gpt-4o-mini"
MAX_TURNS   = 10


async def discover_tools(client: httpx.AsyncClient) -> list[dict]:
    """Fetch available tools from the gateway and convert to OpenAI format."""
    resp = await client.post(f"{GATEWAY_URL}/find_tools", json={"query": ""})
    resp.raise_for_status()
    raw_tools = resp.json()["tools"]

    oai_tools: list[ChatCompletionToolParam] = []
    for t in raw_tools:
        # Build a minimal JSON Schema from the tool's input_schema
        props = {
            k: {"type": "string", "description": f"Value for {k}"}
            for k in (t.get("input_schema") or {})
        }
        oai_tools.append({
            "type": "function",
            "function": {
                "name": f"{t['server_id']}__{t['name']}",   # namespaced
                "description": t.get("description", t["name"]),
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": list(props.keys()),
                },
            },
        })
    return oai_tools


async def call_gateway_tool(
    client: httpx.AsyncClient,
    namespaced_name: str,
    arguments: dict[str, Any],
) -> str:
    """Route a tool call through the adaptive gateway."""
    server_id, tool_name = namespaced_name.split("__", 1)

    resp = await client.post(
        f"{GATEWAY_URL}/route_task",
        json={
            "description": f"Agent call to {tool_name}",
            "server_id": server_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "caller_id": "demo_agent",
            "risk_level": "low",
        },
        timeout=30.0,
    )
    if resp.status_code != 200:
        return f"Error {resp.status_code}: {resp.text}"

    data = resp.json()
    return json.dumps({
        "result": data.get("result"),
        "mode": data.get("mode"),
    })


async def run_agent(user_query: str):
    openai = AsyncOpenAI()

    async with httpx.AsyncClient() as http:
        tools = await discover_tools(http)
        print(f"[agent] discovered {len(tools)} tools")

        messages = [{"role": "user", "content": user_query}]

        for turn in range(MAX_TURNS):
            print(f"\n[agent] ── turn {turn + 1} ─────────────────────────────")

            response = await openai.chat.completions.create(
                model=MODEL,
                messages=messages,
                tools=tools or None,
                tool_choice="auto",
            )

            msg = response.choices[0].message
            messages.append(msg.model_dump(exclude_none=True))

            if msg.tool_calls:
                for tc in msg.tool_calls:
                    fn   = tc.function
                    args = json.loads(fn.arguments or "{}")
                    print(f"[agent] calling {fn.name}({args})")

                    tool_result = await call_gateway_tool(http, fn.name, args)
                    print(f"[agent] result: {tool_result[:200]}")

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": tool_result,
                    })
            else:
                # No more tool calls – final answer
                print(f"\n[agent] ✅ Final answer:\n{msg.content}")
                return msg.content

    print("[agent] ⚠ reached max turns without final answer")
    return None


if __name__ == "__main__":
    query = " ".join(sys.argv[1:]) or "Search the web for recent MCP gateway papers"
    asyncio.run(run_agent(query))
