"""
policy/engine.py
-----------------
Evaluates YAML policy rules against gateway operations.

Policy file structure (policy/policy.yaml):
  version: "1"
  default_action: allow        # allow | deny | require_approval
  rules:
    - id: block_delete_tools
      match:
        operation: call_tool
        tool_name:  ["delete_*", "drop_*", "remove_*"]
      action: deny
      reason: "Destructive tools require admin override"

    - id: approve_high_risk
      match:
        risk_level: ["medium", "high"]
      action: require_approval

    - id: code_mode_medium
      match:
        operation: run_code
        risk_level: medium
      action: require_approval

Matching supports:
  - exact string   "call_tool"
  - glob pattern   "delete_*"
  - list of any of the above
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import Any

import yaml


@dataclass
class PolicyDecision:
    action: str          # allow | deny | require_approval
    rule_id: str | None  # which rule fired (None = default)
    reason: str


class PolicyEngine:
    def __init__(self, policy_path: str):
        self._path = policy_path
        self._load()

    def _load(self):
        with open(self._path) as f:
            cfg = yaml.safe_load(f)
        self._default = cfg.get("default_action", "allow")
        self._rules: list[dict] = cfg.get("rules", [])

    def reload(self):
        """Hot-reload the policy file."""
        self._load()

    def evaluate(self, operation: str, context: dict[str, Any]) -> PolicyDecision:
        """
        Walk rules in order; return the first matching decision.
        Falls back to default_action.
        """
        ctx = {"operation": operation, **context}

        for rule in self._rules:
            if self._matches(rule.get("match", {}), ctx):
                return PolicyDecision(
                    action=rule["action"],
                    rule_id=rule.get("id"),
                    reason=rule.get("reason", f"rule:{rule.get('id','?')}"),
                )

        return PolicyDecision(
            action=self._default,
            rule_id=None,
            reason="default",
        )

    @staticmethod
    def _matches(match_spec: dict, ctx: dict) -> bool:
        """All keys in match_spec must match for the rule to fire."""
        for key, pattern in match_spec.items():
            value = str(ctx.get(key, ""))
            patterns = pattern if isinstance(pattern, list) else [pattern]
            if not any(_glob_match(str(p), value) for p in patterns):
                return False
        return True


def _glob_match(pattern: str, value: str) -> bool:
    return fnmatch.fnmatch(value, pattern) or value == pattern
