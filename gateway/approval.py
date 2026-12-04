"""
gateway/approval.py
-------------------
Human-in-the-loop approval hook.

Workflow:
  1. Gateway creates a pending approval record with a UUID.
  2. A reviewer lists GET /approvals and calls POST /approvals/{id}/decision
     with {"approve": true|false}.
  3. Gateway awaits the asyncio.Event; timeout = TIMEOUT_SECONDS.

Batch approval: an agent asks once for "up to N calls of tool X"
(POST /approvals/batch). Once approved, calls that carry the batch_id use up
one slot each instead of waiting for a reviewer every time. Deny rules and the
taint check still apply to every call.

In production, wire this to Slack/email/PagerDuty via a webhook.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

TIMEOUT_SECONDS = float(os.getenv("APPROVAL_TIMEOUT_SECONDS", "120"))
BATCH_TTL_SECONDS = 15 * 60


@dataclass
class BatchGrant:
    batch_id: str
    caller_id: str
    server_id: str
    tool_name: str
    remaining: int
    expires_at: float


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
        self._batches: dict[str, BatchGrant] = {}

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

    # ── Batch approvals ───────────────────────────────────────────────────

    async def request_batch(
        self,
        caller_id: str,
        server_id: str,
        tool_name: str,
        max_calls: int,
        reason: str = "",
    ) -> tuple[str, bool]:
        """Ask a reviewer once for up to `max_calls` calls. Returns (batch_id, approved)."""
        batch_id = f"batch-{uuid.uuid4()}"
        approved = await self.request(batch_id, {
            "kind": "batch",
            "caller_id": caller_id,
            "server_id": server_id,
            "tool_name": tool_name,
            "max_calls": max_calls,
            "reason": reason,
        })
        if approved:
            self._batches[batch_id] = BatchGrant(
                batch_id=batch_id,
                caller_id=caller_id,
                server_id=server_id,
                tool_name=tool_name,
                remaining=max_calls,
                expires_at=time.time() + BATCH_TTL_SECONDS,
            )
        return batch_id, approved

    def consume_batch(
        self,
        batch_id: str | None,
        caller_id: str,
        server_id: str,
        tool_name: str,
    ) -> bool:
        """Use one slot of an approved batch. False if it doesn't cover this call."""
        if not batch_id:
            return False
        grant = self._batches.get(batch_id)
        if grant is None:
            return False
        if grant.expires_at < time.time():
            self._batches.pop(batch_id, None)
            return False
        if (grant.caller_id, grant.server_id, grant.tool_name) != (caller_id, server_id, tool_name):
            return False
        if grant.remaining <= 0:
            return False
        grant.remaining -= 1
        return True

    def list_batches(self) -> list[dict]:
        now = time.time()
        return [
            {
                "batch_id": g.batch_id,
                "caller_id": g.caller_id,
                "tool": f"{g.server_id}__{g.tool_name}",
                "remaining": g.remaining,
                "expires_in_s": round(g.expires_at - now, 1),
            }
            for g in self._batches.values()
            if g.expires_at > now
        ]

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
