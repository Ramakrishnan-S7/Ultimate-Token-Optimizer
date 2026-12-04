"""
codemode/runner.py
------------------
Code Mode runner: executes an agent-written TypeScript/JavaScript script in a
Deno sandbox with no permissions, and bridges `tools.call(...)` back to the
gateway.

Isolation:
  * Deno is started with no --allow-* flags and --no-prompt, so file, network,
    env, subprocess and FFI access all fail.
  * Remote and npm imports are disabled; eval/Function/Worker are removed
    inside the sandbox (see harness.ts).
  * Wall-clock timeout (process is killed), V8 heap cap, tool-call cap and
    output cap.

The ONLY way out of the sandbox is the tool bridge: a callable supplied by the
gateway, which runs policy checks and audit logging for every call.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

MARK = "\x1eCODEMODE "
# Deno permissions do not cover dynamic import() of local files or data: URLs,
# so the keyword is rejected outright. Escaped keywords (\u0069mport) are a
# syntax error in JS, and eval/Function are removed in the harness.
_IMPORT_RE = re.compile(r"\bimport\b")
HARNESS_PATH = Path(__file__).with_name("harness.ts")

# A bridge receives ("server__tool", arguments) and returns the raw result.
ToolBridge = Callable[[str, dict[str, Any]], Awaitable[Any]]
# A factory builds a bridge for one run (so audit can tag the task).
BridgeFactory = Callable[[str, str, bool], ToolBridge]


class ToolDeniedError(Exception):
    """Raised by a bridge when policy blocks a call made from the sandbox."""


@dataclass
class Limits:
    timeout_s: float = 10.0
    memory_mb: int = 128
    max_tool_calls: int = 50
    max_output_bytes: int = 64_000


@dataclass
class CodeResult:
    ok: bool
    stdout: str = ""
    result: Any = None
    error: str | None = None
    # timeout | memory | syntax | runtime | limit | tool_denied | blocked | sandbox_unavailable
    error_type: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: float = 0.0

    @property
    def code_failed(self) -> bool:
        """Fallback signal for the router: True means retry on the TRIM path."""
        return not self.ok

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["code_failed"] = self.code_failed
        return data


def find_deno() -> str | None:
    return os.getenv("DENO_PATH") or shutil.which("deno")


class DenoCodeRunner:
    def __init__(
        self,
        deno_path: str | None = None,
        limits: Limits | None = None,
        bridge_factory: BridgeFactory | None = None,
    ):
        self.deno_path = deno_path or find_deno()
        self.limits = limits or Limits()
        self.bridge_factory = bridge_factory

    # ── Contract: run_code(script, limits) -> CodeResult ──────────────────

    async def run_code(
        self,
        script: str,
        limits: Limits | None = None,
        *,
        bridge: ToolBridge | None = None,
        context: dict[str, Any] | None = None,
    ) -> CodeResult:
        limits = limits or self.limits
        t0 = time.monotonic()

        if not self.deno_path:
            return CodeResult(
                ok=False,
                error="Deno is not installed (set DENO_PATH or add deno to PATH)",
                error_type="sandbox_unavailable",
            )

        if _IMPORT_RE.search(script):
            return CodeResult(
                ok=False,
                error=(
                    "The word 'import' is not allowed in Code Mode scripts. "
                    "Modules cannot be loaded; use the `tools` object instead."
                ),
                error_type="blocked",
                latency_ms=round((time.monotonic() - t0) * 1000, 2),
            )

        with tempfile.TemporaryDirectory(prefix="codemode-") as tmp:
            entry = Path(tmp) / "main.ts"
            entry.write_text(_build_program(script, limits, context or {}), encoding="utf-8")
            result = await self._run_process(entry, Path(tmp), limits, bridge)

        result.latency_ms = round((time.monotonic() - t0) * 1000, 2)
        return result

    async def execute(
        self,
        code: str,
        context: dict[str, Any] | None = None,
        *,
        task_id: str = "router",
        risk_level: str = "low",
    ) -> dict[str, Any]:
        """Router-facing wrapper. Returns CodeResult as a dict."""
        bridge = (
            self.bridge_factory(task_id, risk_level, False)
            if self.bridge_factory
            else None
        )
        result = await self.run_code(code, bridge=bridge, context=context)
        return result.to_dict()

    # ── Process handling ──────────────────────────────────────────────────

    async def _run_process(
        self,
        entry: Path,
        workdir: Path,
        limits: Limits,
        bridge: ToolBridge | None,
    ) -> CodeResult:
        cmd = [
            self.deno_path, "run",
            "--no-prompt", "--no-config", "--no-lock", "--no-remote",
            "--no-npm", "--cached-only", "--no-check", "--quiet",
            f"--v8-flags=--max-old-space-size={int(limits.memory_mb)}",
            str(entry),
        ]
        env = {
            "PATH": os.environ.get("PATH", ""),
            "DENO_DIR": str(workdir / ".deno"),
            "NO_COLOR": "1",
            "DENO_NO_UPDATE_CHECK": "1",
        }
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workdir),
            env=env,
            limit=8 * 1024 * 1024,
        )
        calls: list[dict[str, Any]] = []
        stray: list[str] = []
        done: dict[str, Any] | None = None

        async def pump() -> None:
            nonlocal done
            assert proc.stdout is not None and proc.stdin is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    return
                line = raw.decode("utf-8", errors="replace").rstrip("\n")
                if not line.startswith(MARK):
                    stray.append(line)
                    continue
                msg = json.loads(line[len(MARK):])
                if msg.get("t") == "done":
                    done = msg
                    return
                if msg.get("t") == "call":
                    reply = await self._handle_call(msg, calls, limits, bridge)
                    proc.stdin.write((json.dumps(reply, default=str) + "\n").encode())
                    await proc.stdin.drain()

        try:
            await asyncio.wait_for(pump(), timeout=limits.timeout_s)
        except asyncio.TimeoutError:
            _kill(proc)
            await proc.wait()
            return CodeResult(
                ok=False,
                error=f"Execution timed out after {limits.timeout_s:g}s",
                error_type="timeout",
                tool_calls=calls,
            )

        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=2)
        except asyncio.TimeoutError:
            _kill(proc)
            err = b""
        stderr = err.decode("utf-8", errors="replace").strip()

        if done is None:
            return CodeResult(
                ok=False,
                stdout="\n".join(stray)[: limits.max_output_bytes],
                error=_clean_stderr(stderr, entry) or "sandbox exited without a result",
                error_type=_classify_crash(stderr),
                tool_calls=calls,
            )

        error_type = None
        if not done.get("ok"):
            error_type = {
                "LimitError": "limit",
                "ToolDeniedError": "tool_denied",
            }.get(done.get("error_type") or "", "runtime")
        return CodeResult(
            ok=bool(done.get("ok")),
            stdout=str(done.get("stdout", ""))[: limits.max_output_bytes],
            result=done.get("result"),
            error=_clean_stderr(done["error"], entry) if done.get("error") else None,
            error_type=error_type,
            tool_calls=calls,
        )

    @staticmethod
    async def _handle_call(
        msg: dict[str, Any],
        calls: list[dict[str, Any]],
        limits: Limits,
        bridge: ToolBridge | None,
    ) -> dict[str, Any]:
        call_id = msg.get("id")
        tool = str(msg.get("tool", ""))
        args = msg.get("args") or {}
        record: dict[str, Any] = {"tool": tool, "status": "error"}
        calls.append(record)

        if len(calls) > limits.max_tool_calls:
            record["status"] = "limit"
            return {"id": call_id, "ok": False, "error_type": "LimitError",
                    "error": f"tool call limit reached ({limits.max_tool_calls})"}
        if bridge is None:
            return {"id": call_id, "ok": False, "error_type": "ToolCallError",
                    "error": "no tool bridge configured for this sandbox"}
        if not isinstance(args, dict):
            return {"id": call_id, "ok": False, "error_type": "TypeError",
                    "error": "tool arguments must be an object"}
        try:
            result = await bridge(tool, args)
        except ToolDeniedError as exc:
            record["status"] = "denied"
            return {"id": call_id, "ok": False, "error_type": "ToolDeniedError",
                    "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return {"id": call_id, "ok": False, "error_type": "ToolCallError",
                    "error": str(exc)}
        record["status"] = "success"
        return {"id": call_id, "ok": True, "result": result}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _build_program(script: str, limits: Limits, context: dict[str, Any]) -> str:
    config = {
        "maxOutputBytes": limits.max_output_bytes,
        "maxToolCalls": limits.max_tool_calls,
        "context": context,
    }
    harness = HARNESS_PATH.read_text(encoding="utf-8")
    return (
        f"const __CODEMODE_CONFIG__ = {json.dumps(config, default=str)};\n"
        f"{harness}\n"
        "async function __codemodeUser(tools: any, context: any): Promise<unknown> {\n"
        f"{script}\n"
        "}\n"
        "__codemodeRun(__codemodeUser);\n"
    )


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _classify_crash(stderr: str) -> str:
    lowered = stderr.lower()
    if "heap out of memory" in lowered or "out of memory" in lowered:
        return "memory"
    if "syntaxerror" in lowered or "parse" in lowered or "expected" in lowered:
        return "syntax"
    return "runtime"


def _clean_stderr(stderr: str, entry: Path) -> str:
    return stderr.replace(entry.as_uri(), "script").replace(str(entry), "script")[:4000]
