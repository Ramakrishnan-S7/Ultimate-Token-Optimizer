"""
router/code_runner.py
----------------------
Kept for import compatibility. Code Mode now runs agent-written TypeScript in
a Deno sandbox with no permissions; see codemode/runner.py.

The previous implementation ran Python with exec() in-process, which is not a
safe sandbox for model-written code.
"""

from codemode.runner import CodeResult, DenoCodeRunner, Limits

# Old name used by the gateway and router.
CodeRunner = DenoCodeRunner

__all__ = ["CodeRunner", "CodeResult", "DenoCodeRunner", "Limits"]
