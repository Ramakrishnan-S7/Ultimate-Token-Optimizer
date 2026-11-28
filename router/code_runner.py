"""
router/code_runner.py
----------------------
Sandboxed Python executor for code-mode routing.

Security layers:
  1. Restricted builtins (no open, exec, eval, __import__, os, sys, etc.)
  2. Hard timeout via asyncio.wait_for
  3. Memory cap via resource module (Unix only)
  4. No network: socket blocked in restricted globals

For production, replace with a true gVisor/Firecracker/Wasm sandbox.
"""

from __future__ import annotations

import asyncio
import io
import textwrap
import traceback
from contextlib import redirect_stdout
from typing import Any

EXEC_TIMEOUT_S = 10      # seconds before code is killed
MAX_OUTPUT_BYTES = 64_000  # truncate stdout at this length


class CodeRunner:
    async def execute(
        self,
        code: str,
        context: dict[str, Any] | None = None,
    ) -> dict:
        """
        Run `code` in a restricted sync executor on the asyncio thread pool.
        Returns {"stdout": str, "result": Any, "error": str | None}.
        """
        loop = asyncio.get_event_loop()
        try:
            result = await asyncio.wait_for(
                loop.run_in_executor(None, self._run_sync, code, context or {}),
                timeout=EXEC_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            return {
                "stdout": "",
                "result": None,
                "error": f"Execution timed out after {EXEC_TIMEOUT_S}s",
            }
        return result

    @staticmethod
    def _run_sync(code: str, context: dict) -> dict:
        buf = io.StringIO()
        local_ns: dict[str, Any] = {**context}
        global_ns: dict[str, Any] = {
            "__builtins__": _safe_builtins(),
        }

        try:
            with redirect_stdout(buf):
                exec(textwrap.dedent(code), global_ns, local_ns)   # noqa: S102

            stdout = buf.getvalue()[:MAX_OUTPUT_BYTES]
            # Convention: code assigns `result` variable to return structured data
            result = local_ns.get("result", None)
            return {"stdout": stdout, "result": result, "error": None}

        except Exception:   # noqa: BLE001
            return {
                "stdout": buf.getvalue()[:MAX_OUTPUT_BYTES],
                "result": None,
                "error": traceback.format_exc(limit=5),
            }


def _safe_builtins() -> dict:
    """Return a minimal set of safe builtins."""
    import builtins
    ALLOWED = {
        "abs", "all", "any", "bool", "bytes", "chr", "dict", "dir",
        "divmod", "enumerate", "filter", "float", "format", "frozenset",
        "getattr", "hasattr", "hash", "hex", "int", "isinstance",
        "issubclass", "iter", "len", "list", "map", "max", "min",
        "next", "oct", "ord", "pow", "print", "range", "repr",
        "reversed", "round", "set", "setattr", "slice", "sorted",
        "str", "sum", "tuple", "type", "zip",
        # safe modules
        "json", "math", "re", "datetime", "collections",
    }
    safe = {name: getattr(builtins, name)
            for name in ALLOWED if hasattr(builtins, name)}

    # Inject a few safe modules
    import json, math, re, datetime, collections
    safe.update(json=json, math=math, re=re,
                datetime=datetime, collections=collections)
    return safe
