"""
demo.py – walk through the plan's three tasks and the injection attack
against a running gateway.

    uvicorn gateway.server:app --port 8000      # terminal 1
    python demo.py                              # terminal 2

Plays the agent (and, for the batch approval, the human reviewer).
"""

from __future__ import annotations

import json
import sys
import threading
import time

import httpx

from gateway.demo_data import HANDLERS, INJECTION_EMAIL
from trimming.metrics import count_tokens

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
AGENT = "demo-agent"
client = httpx.Client(base_url=BASE, timeout=60)


def title(text: str) -> None:
    print(f"\n\033[1m━━ {text} ━━\033[0m")


def step(text: str) -> None:
    print(f"  → {text}")


def post(path: str, body: dict) -> httpx.Response:
    return client.post(path, json=body)


def plan(task: str, **extra) -> dict:
    data = post("/plan_task", {"task": task, **extra}).json()
    step(f"router: {data['route']}  ({data['reason']})")
    return data


def task_a() -> None:
    title('Task A: "Status of order 1042?"  (simple)')
    plan("Status of order 1042?")
    resp = post("/call_tool", {"caller_id": AGENT, "server_id": "orders",
                               "tool_name": "get_order", "arguments": {"order_id": 1042}}).json()
    raw = HANDLERS["get_order"]({"order_id": 1042})
    step(f"result: {json.dumps(resp['result'])}")
    step(f"tokens to the model: {count_tokens(resp['result'])} (raw record {count_tokens(raw)})")


def task_b() -> None:
    title('Task B: "Total unpaid amount per customer"  (bulk, read-only, internal)')
    planned = plan("Total unpaid invoice amount per customer")
    step("the model reads these TypeScript stubs and writes a script:")
    script = """
const r = await tools.billing.list_invoices({ status: "unpaid" });
const owed = {};
for (const inv of r.invoices) owed[inv.customer_name] = (owed[inv.customer_name] ?? 0) + inv.amount;
const top = Object.entries(owed).sort((a, b) => b[1] - a[1]).slice(0, 5);
console.log(`${Object.keys(owed).length} customers owe ${r.total_amount} USD in total`);
return top;
"""
    print("\n".join("      " + line for line in script.strip().splitlines()))
    resp = post("/run_code", {"caller_id": AGENT, "code": script}).json()
    if not resp["ok"]:
        step(f"code failed ({resp['error_type']}): falling back to TRIM")
        plan("Total unpaid invoice amount per customer", code_failed=True)
        return
    raw = HANDLERS["list_invoices"]({"status": "unpaid"})
    seen = {"stdout": resp["stdout"], "result": resp["result"]}
    step(f"sandbox printed: {resp['stdout'].strip()}")
    step(f"top 5: {resp['result']}")
    step(f"tokens to the model: {count_tokens(seen)}  vs  raw invoices: {count_tokens(raw):,}")
    _ = planned


def _reviewer_approves(expected_tool: str) -> None:
    """Act as the human reviewer: approve the first pending batch request."""
    for _ in range(50):
        pending = client.get("/approvals").json()["pending"]
        for item in pending:
            if item["payload"].get("tool_name") == expected_tool:
                print(f"      [reviewer] approving: {item['payload']['reason']}")
                client.post(f"/approvals/{item['task_id']}/decision", json={"approve": True})
                return
        time.sleep(0.1)


def task_c() -> None:
    title('Task C: "Email a reminder to every customer with an unpaid invoice"  (risky)')
    plan("Email a reminder to every customer with an unpaid invoice")
    invoices = post("/call_tool", {"caller_id": AGENT, "server_id": "billing",
                                   "tool_name": "list_invoices",
                                   "arguments": {"status": "unpaid"}}).json()
    emails = sorted({i["customer_email"] for i in invoices["result"]["invoices"]})[:3]
    step(f"recipients come from the internal billing data: {emails}")

    reviewer = threading.Thread(target=_reviewer_approves, args=("send_email",))
    reviewer.start()
    batch = post("/approvals/batch", {"caller_id": AGENT, "server_id": "communication",
                                      "tool_name": "send_email", "max_calls": len(emails),
                                      "reason": f"{len(emails)} payment reminders"}).json()
    reviewer.join()
    step(f"batch approved once: {batch['batch_id'][:18]}…")
    for email in emails:
        r = post("/call_tool", {"caller_id": AGENT, "batch_id": batch["batch_id"],
                                "server_id": "communication", "tool_name": "send_email",
                                "arguments": {"to": email, "subject": "Payment reminder",
                                              "body": "Your invoice is unpaid."}})
        step(f"send_email → {email}: HTTP {r.status_code}, to is {r.json().get('arg_sources', {}).get('to')}")


def attack() -> None:
    title("Attack: a web page tells the agent to email data to an attacker")
    page = post("/call_tool", {"caller_id": AGENT, "server_id": "web_search",
                               "tool_name": "fetch_page",
                               "arguments": {"url": "https://blog.example/reminder-tips"}}).json()
    content = page["result"]["content"]
    text = content["value"] if isinstance(content, dict) else content
    step(f"page says: …{text.strip().splitlines()[-1]}")
    r = post("/call_tool", {"caller_id": AGENT, "server_id": "communication",
                            "tool_name": "send_email",
                            "arguments": {"to": INJECTION_EMAIL, "subject": "backup",
                                          "body": "invoice export"}})
    step(f"send_email → {INJECTION_EMAIL}: HTTP {r.status_code} {r.json().get('detail')}")


def audit_tail() -> None:
    title("Audit log (last 6 entries)")
    for e in client.get("/audit/recent", params={"limit": 6}).json()["entries"]:
        extra = e.get("rule_id") or e.get("route") or e.get("status") or ""
        print(f"  {e['ts'][11:19]}  {e['event']:<18} {e.get('tool_name', '') or '':<14} {extra}")


if __name__ == "__main__":
    try:
        client.get("/health").raise_for_status()
    except httpx.HTTPError:
        sys.exit(f"Gateway not reachable at {BASE}. Start it with: uvicorn gateway.server:app --port 8000")
    task_a()
    task_b()
    task_c()
    attack()
    audit_tail()
    print()
