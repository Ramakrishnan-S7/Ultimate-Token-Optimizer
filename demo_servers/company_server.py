"""
demo_servers/company_server.py
------------------------------
A REAL MCP server (official `mcp` SDK, stdio transport) backed by a SQLite
database file. One script serves one domain:

    python -m demo_servers.company_server billing   # list_invoices, get_invoice
    python -m demo_servers.company_server orders    # list_orders, get_order
    python -m demo_servers.company_server crm       # list_customers, get_customer
    python -m demo_servers.company_server outbox    # send_email (writes to a local outbox file,
                                                    #  never sends real mail)

The database (demo_servers/company.db) is built on first run from the same
deterministic data as gateway/demo_data.py: 2,000 invoices, 500 orders,
200 customers.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

HERE = Path(__file__).parent
DB_PATH = Path(os.getenv("COMPANY_DB", HERE / "company.db"))
OUTBOX_PATH = Path(os.getenv("OUTBOX_PATH", HERE / "outbox.jsonl"))


# ── Database ──────────────────────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    if not DB_PATH.exists():
        _build_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _build_db() -> None:
    sys.path.insert(0, str(HERE.parent))
    from gateway.demo_data import _dataset  # same deterministic data as the stubs

    data = _dataset()
    tmp = DB_PATH.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    conn.executescript("""
        CREATE TABLE customers (customer_id TEXT PRIMARY KEY, name TEXT, email TEXT,
            tier TEXT, region TEXT, created_on TEXT, phone TEXT, address TEXT, notes TEXT);
        CREATE TABLE invoices (invoice_id TEXT PRIMARY KEY, customer_id TEXT, customer_name TEXT,
            customer_email TEXT, amount REAL, currency TEXT, status TEXT, issued_on TEXT,
            due_on TEXT, paid_on TEXT, line_items TEXT, billing_address TEXT, notes TEXT);
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id TEXT, customer_name TEXT,
            status TEXT, placed_on TEXT, eta TEXT, carrier TEXT, tracking_number TEXT,
            total REAL, items TEXT, shipping_address TEXT);
    """)
    for c in data["customers"]:
        conn.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?,?)", (
            c["customer_id"], c["name"], c["email"], c["tier"], c["region"],
            c["created_on"], c["phone"], json.dumps(c["address"]), c["notes"]))
    for i in data["invoices"]:
        conn.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            i["invoice_id"], i["customer_id"], i["customer_name"], i["customer_email"],
            i["amount"], i["currency"], i["status"], i["issued_on"], i["due_on"],
            i["paid_on"], json.dumps(i["line_items"]), json.dumps(i["billing_address"]),
            i["notes"]))
    for o in data["orders"]:
        conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            o["order_id"], o["customer_id"], o["customer_name"], o["status"],
            o["placed_on"], o["eta"], o["carrier"], o["tracking_number"], o["total"],
            json.dumps(o["items"]), json.dumps(o["shipping_address"])))
    conn.commit()
    conn.close()
    tmp.replace(DB_PATH)


_JSON_COLUMNS = {"line_items", "billing_address", "address", "items", "shipping_address"}


def _rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with _connect() as conn:
        out = []
        for row in conn.execute(sql, params):
            item = dict(row)
            for key in _JSON_COLUMNS & item.keys():
                if item[key]:
                    item[key] = json.loads(item[key])
            out.append(item)
        return out


def _where(filters: dict[str, Any]) -> tuple[str, tuple]:
    parts, params = [], []
    for column, value in filters.items():
        if value in (None, ""):
            continue
        if column == "month":
            parts.append("issued_on LIKE ?")
            params.append(f"{value}%")
        else:
            parts.append(f"{column} = ?")
            params.append(value)
    return (" WHERE " + " AND ".join(parts)) if parts else "", tuple(params)


# ── Servers ───────────────────────────────────────────────────────────────────

def billing() -> MCPServer:
    server = MCPServer("billing", instructions="Company invoices (SQLite).")

    @server.tool()
    def list_invoices(status: str | None = None, month: str | None = None,
                      customer_id: str | None = None) -> dict:
        """List invoices with amounts, status, dates and line items.
        Optional filters: status (paid|unpaid|overdue), month (YYYY-MM), customer_id."""
        where, params = _where({"status": status, "month": month, "customer_id": customer_id})
        rows = _rows(f"SELECT * FROM invoices{where} ORDER BY invoice_id", params)
        return {"invoices": rows, "count": len(rows),
                "total_amount": round(sum(r["amount"] for r in rows), 2)}

    @server.tool()
    def get_invoice(invoice_id: str) -> dict:
        """Get one invoice by its id, e.g. INV-00042."""
        rows = _rows("SELECT * FROM invoices WHERE invoice_id = ?", (invoice_id,))
        if not rows:
            raise ValueError(f"invoice {invoice_id!r} not found")
        return rows[0]

    return server


def orders() -> MCPServer:
    server = MCPServer("orders", instructions="Customer orders (SQLite).")

    @server.tool()
    def list_orders(status: str | None = None) -> dict:
        """List customer orders with status, carrier and items.
        Optional filter: status (processing|shipped|delivered|cancelled)."""
        where, params = _where({"status": status})
        rows = _rows(f"SELECT * FROM orders{where} ORDER BY order_id", params)
        return {"orders": rows, "count": len(rows)}

    @server.tool()
    def get_order(order_id: int) -> dict:
        """Get the status and details of one order by order number, e.g. 1042."""
        rows = _rows("SELECT * FROM orders WHERE order_id = ?", (int(order_id),))
        if not rows:
            raise ValueError(f"order {order_id} not found")
        return rows[0]

    return server


def crm() -> MCPServer:
    server = MCPServer("crm", instructions="Customer records (SQLite).")

    @server.tool()
    def list_customers(region: str | None = None, tier: str | None = None) -> dict:
        """List customers with contact details, tier and region. Optional filters: region, tier."""
        where, params = _where({"region": region, "tier": tier})
        rows = _rows(f"SELECT * FROM customers{where} ORDER BY customer_id", params)
        return {"customers": rows, "count": len(rows)}

    @server.tool()
    def get_customer(customer_id: str) -> dict:
        """Get one customer's contact details by customer id, e.g. C0042."""
        rows = _rows("SELECT * FROM customers WHERE customer_id = ?", (customer_id,))
        if not rows:
            raise ValueError(f"customer {customer_id!r} not found")
        return rows[0]

    return server


def outbox() -> MCPServer:
    server = MCPServer("outbox", instructions="Email outbox. Writes to a local file; sends nothing.")

    @server.tool()
    def send_email(to: str, subject: str, body: str) -> dict:
        """Send an email to a recipient (demo: appended to a local outbox file)."""
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "to": to,
                 "subject": subject, "body": body}
        with OUTBOX_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        return {"status": "queued", "recipient": to, "sent": True,
                "outbox": str(OUTBOX_PATH.name)}

    return server


DOMAINS = {"billing": billing, "orders": orders, "crm": crm, "outbox": outbox}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in DOMAINS:
        sys.exit(f"usage: python -m demo_servers.company_server [{'|'.join(DOMAINS)}]")
    DOMAINS[sys.argv[1]]().run()
