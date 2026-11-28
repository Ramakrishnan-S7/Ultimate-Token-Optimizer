"""
gateway/approval.py
-------------------
Human-in-the-loop approval hook.

Workflow:
  1. Gateway creates a pending approval record with a UUID.
  2. External reviewer calls POST /approvals/{id}/decision with approve|deny.
  3. Gateway awaits the asyncio.Event; timeout = TIMEOUT_SECONDS.

In production, wire this to Slack/email/PagerDuty via a webhook.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

TIMEOUT_SECONDS = 120   # 2-minute approval window


@dataclass
class PendingApproval:
    task_id: str
    payload: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    event: asyncio.Event = field(default_factory=asyncio.Event)
    approved: bool = False
    decided_at: float | None = None


class ApprovalHook:
    def __init__(self):
        self._pending: dict[str, PendingApproval] = {}

    async def request(self, task_id: str, payload: dict[str, Any]) -> bool:
        """
        Suspend the request until a reviewer approves or denies it,
        or until TIMEOUT_SECONDS elapses.

        Returns True if approved, False if denied/timed-out.
        """
        pa = PendingApproval(task_id=task_id, payload=payload)
        self._pending[task_id] = pa

        print(f"[approval] ⏳  pending task={task_id}  payload={payload!r}")

        try:
            await asyncio.wait_for(pa.event.wait(), timeout=TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            print(f"[approval] ⌛  timeout task={task_id}")
            pa.approved = False

        self._pending.pop(task_id, None)
        return pa.approved

    def decide(self, task_id: str, approved: bool) -> bool:
        """Called by the /approvals/{id}/decision endpoint."""
        pa = self._pending.get(task_id)
        if pa is None:
            return False
        pa.approved = approved
        pa.decided_at = time.time()
        pa.event.set()
        action = "✅ approved" if approved else "❌ denied"
        print(f"[approval] {action} task={task_id}")
        return True

    def list_pending(self) -> list[dict]:
        now = time.time()
        return [
            {
                "task_id": pa.task_id,
                "payload": pa.payload,
                "age_s": round(now - pa.created_at, 1),
            }
            for pa in self._pending.values()
        ]
