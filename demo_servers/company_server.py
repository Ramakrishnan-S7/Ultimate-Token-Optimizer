
"""
demo_servers/company_server.py

MCP servers backed by SQLite.

Domains:
    billing  - Invoice management
    orders   - Order management
    crm      - Customer management
    outbox   - Demo email outbox
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import date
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
    from gateway.demo_data import _dataset

    data = _dataset()
    tmp = DB_PATH.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)

    conn.executescript("""
        CREATE TABLE customers (
            customer_id TEXT PRIMARY KEY,
            name TEXT,
            email TEXT,
            tier TEXT,
            region TEXT,
            created_on TEXT,
            phone TEXT,
            address TEXT,
            notes TEXT
        );

        CREATE TABLE invoices (
            invoice_id TEXT PRIMARY KEY,
            customer_id TEXT,
            customer_name TEXT,
            customer_email TEXT,
            amount REAL,
            currency TEXT,
            status TEXT,
            issued_on TEXT,
            due_on TEXT,
            paid_on TEXT,
            line_items TEXT,
            billing_address TEXT,
            notes TEXT
        );

        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY,
            customer_id TEXT,
            customer_name TEXT,
            status TEXT,
            placed_on TEXT,
            eta TEXT,
            carrier TEXT,
            tracking_number TEXT,
            total REAL,
            items TEXT,
            shipping_address TEXT
        );
    """)

    for c in data["customers"]:
        conn.execute(
            "INSERT INTO customers VALUES (?,?,?,?,?,?,?,?,?)",
            (
                c["customer_id"], c["name"], c["email"], c["tier"],
                c["region"], c["created_on"], c["phone"],
                json.dumps(c["address"]), c["notes"]
            )
        )

    for i in data["invoices"]:
        conn.execute(
            "INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                i["invoice_id"], i["customer_id"], i["customer_name"],
                i["customer_email"], i["amount"], i["currency"],
                i["status"], i["issued_on"], i["due_on"], i["paid_on"],
                json.dumps(i["line_items"]),
                json.dumps(i["billing_address"]), i["notes"]
            )
        )

    for o in data["orders"]:
        conn.execute(
            "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                o["order_id"], o["customer_id"], o["customer_name"],
                o["status"], o["placed_on"], o["eta"], o["carrier"],
                o["tracking_number"], o["total"], json.dumps(o["items"]),
                json.dumps(o["shipping_address"])
            )
        )

    conn.commit()
    conn.close()
    tmp.replace(DB_PATH)


_JSON_COLUMNS = {
    "line_items", "billing_address", "address",
    "items", "shipping_address"
}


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

    return (
        (" WHERE " + " AND ".join(parts)) if parts else "",
        tuple(params)
    )


# ── Billing Server ────────────────────────────────────────────────────────────

def billing() -> MCPServer:
    server = MCPServer(
        "billing",
        instructions="Company invoice management and financial reporting (SQLite)."
    )

    @server.tool()
    def list_invoices(
        status: str | None = None,
        month: str | None = None,
        customer_id: str | None = None
    ) -> dict:
        """List invoices with amounts, status, dates and line items.
        Optional filters: status (paid|unpaid|overdue), month (YYYY-MM), customer_id."""
        where, params = _where({
            "status": status,
            "month": month,
            "customer_id": customer_id
        })

        rows = _rows(
            f"SELECT * FROM invoices{where} ORDER BY invoice_id",
            params
        )

        return {
            "invoices": rows,
            "count": len(rows),
            "total_amount": round(sum(r["amount"] for r in rows), 2)
        }

    @server.tool()
    def get_invoice(invoice_id: str) -> dict:
        """Get one invoice by its id, e.g. INV-00042."""
        rows = _rows(
            "SELECT * FROM invoices WHERE invoice_id = ?",
            (invoice_id,)
        )

        if not rows:
            raise ValueError(f"Invoice {invoice_id!r} not found")

        return rows[0]

    @server.tool()
    def search_invoices(
        query: str,
        status: str | None = None,
        limit: int = 20
    ) -> dict:
        """Search invoices by invoice ID, customer name, email or notes.
        Optional status filter. Maximum 100 results."""
        if not query.strip():
            raise ValueError("Search query cannot be empty")

        if status and status not in ("paid", "unpaid", "overdue"):
            raise ValueError("Invalid invoice status")

        limit = max(1, min(limit, 100))
        pattern = f"%{query.strip()}%"

        sql = """
            SELECT * FROM invoices
            WHERE (
                invoice_id LIKE ?
                OR customer_name LIKE ?
                OR customer_email LIKE ?
                OR notes LIKE ?
            )
        """
        params: list[Any] = [pattern] * 4

        if status:
            sql += " AND status = ?"
            params.append(status)

        sql += " ORDER BY invoice_id LIMIT ?"
        params.append(limit)

        rows = _rows(sql, tuple(params))

        return {
            "query": query,
            "invoices": rows,
            "count": len(rows)
        }

    @server.tool()
    def list_overdue_invoices(
        customer_id: str | None = None,
        limit: int = 100
    ) -> dict:
        """List overdue invoices, including unpaid invoices past their due date."""
        limit = max(1, min(limit, 500))

        sql = """
            SELECT * FROM invoices
            WHERE (
                status = 'overdue'
                OR (status = 'unpaid' AND due_on < ?)
            )
        """
        params: list[Any] = [date.today().isoformat()]

        if customer_id:
            sql += " AND customer_id = ?"
            params.append(customer_id)

        sql += " ORDER BY due_on LIMIT ?"
        params.append(limit)

        rows = _rows(sql, tuple(params))

        return {
            "invoices": rows,
            "count": len(rows),
            "total_overdue_amount": round(
                sum(r["amount"] for r in rows), 2
            )
        }

    @server.tool()
    def update_invoice_status(
        invoice_id: str,
        status: str
    ) -> dict:
        """Update invoice status to paid, unpaid or overdue.
        Sets paid_on when marked paid."""
        if status not in ("paid", "unpaid", "overdue"):
            raise ValueError("Status must be paid, unpaid or overdue")

        with _connect() as conn:
            existing = conn.execute(
                "SELECT invoice_id FROM invoices WHERE invoice_id = ?",
                (invoice_id,)
            ).fetchone()

            if not existing:
                raise ValueError(f"Invoice {invoice_id!r} not found")

            paid_on = date.today().isoformat() if status == "paid" else None

            conn.execute(
                """
                UPDATE invoices
                SET status = ?, paid_on = ?
                WHERE invoice_id = ?
                """,
                (status, paid_on, invoice_id)
            )

        return {
            "invoice_id": invoice_id,
            "status": status,
            "paid_on": paid_on,
            "updated": True
        }

    @server.tool()
    def create_invoice(
        customer_id: str,
        amount: float,
        due_on: str,
        notes: str = ""
    ) -> dict:
        """Create an invoice for an existing customer.
        Amount must be positive. Due date must use YYYY-MM-DD."""
        if amount <= 0:
            raise ValueError("Invoice amount must be positive")

        try:
            date.fromisoformat(due_on)
        except ValueError:
            raise ValueError("Due date must use YYYY-MM-DD format")

        with _connect() as conn:
            customer = conn.execute(
                "SELECT * FROM customers WHERE customer_id = ?",
                (customer_id,)
            ).fetchone()

            if not customer:
                raise ValueError(f"Customer {customer_id!r} not found")

            latest = conn.execute(
                """
                SELECT invoice_id FROM invoices
                WHERE invoice_id GLOB 'INV-[0-9]*'
                """
            ).fetchall()

            numbers = []
            for row in latest:
                suffix = row["invoice_id"].replace("INV-", "", 1)
                if suffix.isdigit():
                    numbers.append(int(suffix))

            next_number = max(numbers, default=0) + 1
            invoice_id = f"INV-{next_number:05d}"

            currency_row = conn.execute(
                "SELECT currency FROM invoices LIMIT 1"
            ).fetchone()
            currency = currency_row["currency"] if currency_row else "USD"

            issued_on = date.today().isoformat()
            line_items = [{
                "description": "Service",
                "amount": round(amount, 2)
            }]

            conn.execute(
                """
                INSERT INTO invoices (
                    invoice_id, customer_id, customer_name,
                    customer_email, amount, currency, status,
                    issued_on, due_on, paid_on, line_items,
                    billing_address, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invoice_id,
                    customer["customer_id"],
                    customer["name"],
                    customer["email"],
                    amount,
                    currency,
                    "unpaid",
                    issued_on,
                    due_on,
                    None,
                    json.dumps(line_items),
                    customer["address"],
                    notes
                )
            )

        return {
            "invoice_id": invoice_id,
            "customer_id": customer_id,
            "amount": round(amount, 2),
            "currency": currency,
            "status": "unpaid",
            "issued_on": issued_on,
            "due_on": due_on,
            "created": True
        }

    @server.tool()
    def revenue_summary(
        month: str | None = None
    ) -> dict:
        """Generate revenue totals grouped by invoice status and currency.
        Optional month filter in YYYY-MM format."""
        if month:
            try:
                if len(month) != 7:
                    raise ValueError
                date.fromisoformat(month + "-01")
            except ValueError:
                raise ValueError("Month must use YYYY-MM format")

        where = ""
        params: tuple = ()

        if month:
            where = " WHERE issued_on LIKE ?"
            params = (f"{month}%",)

        with _connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    currency,
                    status,
                    COUNT(*) AS invoice_count,
                    ROUND(SUM(amount), 2) AS total_amount
                FROM invoices
                {where}
                GROUP BY currency, status
                ORDER BY currency, status
                """,
                params
            ).fetchall()

        summary = [dict(row) for row in rows]

        return {
            "month": month or "all",
            "breakdown": summary,
            "group_count": len(summary)
        }

    return server


# ── Orders Server ─────────────────────────────────────────────────────────────

def orders() -> MCPServer:
    server = MCPServer("orders", instructions="Customer orders (SQLite).")

    @server.tool()
    def list_orders(status: str | None = None) -> dict:
        """List customer orders with status, carrier and items.
        Optional filter: status (processing|shipped|delivered|cancelled)."""
        where, params = _where({"status": status})
        rows = _rows(
            f"SELECT * FROM orders{where} ORDER BY order_id",
            params
        )
        return {"orders": rows, "count": len(rows)}

    @server.tool()
    def get_order(order_id: int) -> dict:
        """Get the status and details of one order by order number, e.g. 1042."""
        rows = _rows(
            "SELECT * FROM orders WHERE order_id = ?",
            (int(order_id),)
        )
        if not rows:
            raise ValueError(f"Order {order_id} not found")
        return rows[0]

    @server.tool()
    def search_orders(
        query: str,
        status: str | None = None,
        limit: int = 20
    ) -> dict:
        """Search orders by order ID, customer name, customer ID or tracking number.
        Optional status filter. Maximum 100 results."""
        if not query.strip():
            raise ValueError("Search query cannot be empty")
        if status and status not in ("processing", "shipped", "delivered", "cancelled"):
            raise ValueError("Invalid order status")

        limit = max(1, min(limit, 100))
        pattern = f"%{query.strip()}%"
        sql = """
            SELECT * FROM orders
            WHERE (CAST(order_id AS TEXT) LIKE ?
                OR customer_name LIKE ?
                OR customer_id LIKE ?
                OR tracking_number LIKE ?)
        """
        params: list[Any] = [pattern] * 4
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY order_id DESC LIMIT ?"
        params.append(limit)
        rows = _rows(sql, tuple(params))
        return {"query": query, "orders": rows, "count": len(rows)}

    @server.tool()
    def create_order(
        customer_id: str,
        total: float,
        items: list[dict[str, Any]],
        shipping_address: str,
        eta: str
    ) -> dict:
        """Create an order for an existing customer.
        Requires a positive total, at least one item, a shipping address and ETA (YYYY-MM-DD)."""
        if total <= 0:
            raise ValueError("Order total must be positive")
        if not items:
            raise ValueError("At least one order item is required")
        if not shipping_address.strip():
            raise ValueError("Shipping address cannot be empty")
        try:
            date.fromisoformat(eta)
        except ValueError:
            raise ValueError("ETA must use YYYY-MM-DD format")

        with _connect() as conn:
            customer = conn.execute(
                "SELECT customer_id, name FROM customers WHERE customer_id = ?",
                (customer_id,)
            ).fetchone()
            if not customer:
                raise ValueError(f"Customer {customer_id!r} not found")

            row = conn.execute("SELECT COALESCE(MAX(order_id), 0) + 1 AS next_id FROM orders").fetchone()
            order_id = int(row["next_id"])
            placed_on = date.today().isoformat()
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, customer_id, customer_name, status, placed_on,
                    eta, carrier, tracking_number, total, items, shipping_address
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id, customer["customer_id"], customer["name"],
                    "processing", placed_on, eta, "Pending", None,
                    round(total, 2), json.dumps(items), json.dumps({"address": shipping_address})
                )
            )

        return {
            "order_id": order_id,
            "customer_id": customer_id,
            "total": round(total, 2),
            "status": "processing",
            "placed_on": placed_on,
            "eta": eta,
            "created": True
        }

    @server.tool()
    def update_order_status(
        order_id: int,
        status: str,
        carrier: str | None = None,
        tracking_number: str | None = None,
        eta: str | None = None
    ) -> dict:
        """Update an order status and optionally set carrier, tracking number or ETA.
        Status must be processing, shipped, delivered or cancelled."""
        if status not in ("processing", "shipped", "delivered", "cancelled"):
            raise ValueError("Status must be processing, shipped, delivered or cancelled")
        if eta:
            try:
                date.fromisoformat(eta)
            except ValueError:
                raise ValueError("ETA must use YYYY-MM-DD format")

        with _connect() as conn:
            existing = conn.execute(
                "SELECT order_id FROM orders WHERE order_id = ?", (int(order_id),)
            ).fetchone()
            if not existing:
                raise ValueError(f"Order {order_id} not found")
            conn.execute(
                """
                UPDATE orders
                SET status = ?,
                    carrier = COALESCE(?, carrier),
                    tracking_number = COALESCE(?, tracking_number),
                    eta = COALESCE(?, eta)
                WHERE order_id = ?
                """,
                (status, carrier, tracking_number, eta, int(order_id))
            )

        return {"order_id": int(order_id), "status": status, "updated": True}

    @server.tool()
    def track_shipment(order_id: int) -> dict:
        """Get shipment status, carrier, tracking number and estimated delivery for an order."""
        rows = _rows(
            "SELECT order_id, customer_name, status, carrier, tracking_number, eta FROM orders WHERE order_id = ?",
            (int(order_id),)
        )
        if not rows:
            raise ValueError(f"Order {order_id} not found")
        return rows[0]

    @server.tool()
    def order_statistics() -> dict:
        """Summarize order counts and order value grouped by status."""
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT status, COUNT(*) AS order_count,
                       ROUND(SUM(total), 2) AS total_value
                FROM orders
                GROUP BY status
                ORDER BY status
                """
            ).fetchall()
            overall = conn.execute(
                "SELECT COUNT(*) AS order_count, ROUND(COALESCE(SUM(total), 0), 2) AS total_value FROM orders"
            ).fetchone()
        return {
            "by_status": [dict(row) for row in rows],
            "total_orders": overall["order_count"],
            "total_value": overall["total_value"]
        }

    return server


# ── CRM Server ────────────────────────────────────────────────────────────────

def crm() -> MCPServer:
    server = MCPServer("crm", instructions="Customer records (SQLite).")

    @server.tool()
    def list_customers(
        region: str | None = None,
        tier: str | None = None
    ) -> dict:
        """List customers with contact details, tier and region.
        Optional filters: region, tier."""
        where, params = _where({
            "region": region,
            "tier": tier
        })
        rows = _rows(
            f"SELECT * FROM customers{where} ORDER BY customer_id",
            params
        )
        return {"customers": rows, "count": len(rows)}

    @server.tool()
    def get_customer(customer_id: str) -> dict:
        """Get one customer's contact details by customer id, e.g. C0042."""
        rows = _rows(
            "SELECT * FROM customers WHERE customer_id = ?",
            (customer_id,)
        )
        if not rows:
            raise ValueError(f"Customer {customer_id!r} not found")
        return rows[0]

    return server


# ── Communication Server ──────────────────────────────────────────────────────

def outbox() -> MCPServer:
    server = MCPServer(
        "outbox",
        instructions="Email outbox. Writes to a local file; sends nothing."
    )

    @server.tool()
    def send_email(to: str, subject: str, body: str) -> dict:
        """Send an email to a recipient (demo: appended to a local outbox file)."""
        OUTBOX_PATH.parent.mkdir(parents=True, exist_ok=True)

        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "to": to,
            "subject": subject,
            "body": body
        }

        with OUTBOX_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

        return {
            "status": "queued",
            "recipient": to,
            "sent": True,
            "outbox": str(OUTBOX_PATH.name)
        }

    return server


DOMAINS = {
    "billing": billing,
    "orders": orders,
    "crm": crm,
    "outbox": outbox
}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in DOMAINS:
        sys.exit(
            f"usage: python -m demo_servers.company_server "
            f"[{'|'.join(DOMAINS)}]"
        )

    DOMAINS[sys.argv[1]]().run()
