"""
agents/demo_agent.py
--------------------
Demo agent built with the OpenAI Agents SDK that uses the MCP Adaptive Gateway
as its tool backend.

The agent:
  1. Sends normal requests to the gateway's deterministic /execute_request path.
  2. Uses the OpenAI model only when the gateway explicitly requests fallback.
  3. Routes fallback tool calls through POST /route_task.

Run:
  Copy .env.example to .env and add your API key for fallback requests.
  python agents/demo_agent.py "Search the web for recent MCP papers"

Requires:
  pip install openai httpx
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://localhost:8000")
MODEL       = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
MAX_TURNS   = 10


async def discover_tools(
    client: httpx.AsyncClient,
    user_query: str,
) -> list[dict]:
    """Fetch available tools from the gateway and convert to OpenAI format."""
    resp = await client.post(
        f"{GATEWAY_URL}/find_tools",
        json={"query": user_query},
    )
    resp.raise_for_status()
    raw_tools = resp.json()["tools"]
    return _openai_tool_definitions(raw_tools)


def _openai_tool_definitions(raw_tools: list[dict]) -> list[dict]:
    oai_tools = []
    for t in raw_tools:
        tool_name = t["name"]
        namespace = f"{t['server_id']}__"
        if not tool_name.startswith(namespace):
            tool_name = f"{namespace}{tool_name}"

        schema = t.get("input_schema") or {}
        if not isinstance(schema.get("properties"), dict):
            schema = {
                "type": "object",
                "properties": {
                    key: (
                        value
                        if isinstance(value, dict)
                        else {"type": str(value), "description": f"Value for {key}"}
                    )
                    for key, value in schema.items()
                },
                "required": list(schema.keys()),
                "additionalProperties": False,
            }
        oai_tools.append({
            "type": "function",
            "function": {
                "name": tool_name,
                "description": t.get("description", t["name"]),
                "parameters": schema,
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
    async with httpx.AsyncClient() as http:
        response = await http.post(
            f"{GATEWAY_URL}/execute_request",
            json={
                "request": user_query,
                "caller_id": "demo_agent",
                "risk_level": "low",
            },
            timeout=30.0,
        )
        response.raise_for_status()
        selection = response.json()

        if selection["decision"] == "DIRECT_EXECUTION":
            result = json.dumps(selection.get("result"), ensure_ascii=False)
            print(f"[agent] gateway executed {selection['tool']['name']}")
            print(f"[agent] result: {result[:500]}")
            return result

        if selection["decision"] == "CLARIFICATION":
            clarification = {
                "message": selection["reason"],
                "missing_arguments": selection.get("missing_arguments", []),
                "argument_errors": selection.get("argument_errors", {}),
            }
            print(f"[agent] clarification needed: {clarification}")
            return json.dumps(clarification, ensure_ascii=False)

        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError(
                "OPENAI_API_KEY is missing. Add your key to the repository-root "
                ".env file or set it in the environment to use agent fallback."
            )

        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise RuntimeError(
                "Install openai to use AGENT_FALLBACK requests"
            ) from exc

        openai = AsyncOpenAI(api_key=api_key)
        tools = _openai_tool_definitions(selection.get("candidates", []))
        print(
            f"[agent] gateway requested agent fallback: {selection['reason']}"
        )
        print(f"[agent] received {len(tools)} ranked candidate tools")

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
