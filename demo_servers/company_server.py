
"""
demo_servers/company_server.py

MCP servers backed by SQLite.

Domains:
    billing  - Invoice management
    orders   - Order management
    crm      - Customer management
    outbox   - Demo email outbox
    inventory - Product and warehouse stock management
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
    _ensure_inventory_schema(conn)
    return conn


def _ensure_inventory_schema(conn: sqlite3.Connection) -> None:
    """Create and seed inventory storage without disturbing existing records."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            product_id TEXT PRIMARY KEY,
            sku TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            warehouse TEXT NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity >= 0),
            reorder_level INTEGER NOT NULL DEFAULT 10 CHECK(reorder_level >= 0),
            unit_price REAL NOT NULL DEFAULT 0 CHECK(unit_price >= 0),
            supplier TEXT,
            updated_on TEXT NOT NULL
        )
    """)
    seed = [
        ("PRD-0001", "ELEC-1001", "Wireless Keyboard", "Electronics", "Chennai", 85, 20, 2499.50, "KeyTech"),
        ("PRD-0002", "ELEC-1002", "Wireless Mouse", "Electronics", "Chennai", 120, 25, 899.00, "KeyTech"),
        ("PRD-0003", "ELEC-1003", "USB-C Hub", "Electronics", "Bengaluru", 18, 20, 1799.00, "ConnectPro"),
        ("PRD-0004", "ELEC-1004", "Mechanical Keyboard", "Electronics", "Mumbai", 12, 15, 4599.00, "KeyTech"),
        ("PRD-0005", "ELEC-1005", "27-inch Monitor", "Electronics", "Delhi", 32, 8, 14999.00, "ViewMax"),
        ("PRD-0006", "ELEC-1006", "Webcam 1080p", "Electronics", "Hyderabad", 7, 12, 3299.00, "ViewMax"),
        ("PRD-0007", "COMP-2001", "16GB DDR5 RAM", "Components", "Chennai", 45, 10, 3899.00, "MemoryWorks"),
        ("PRD-0008", "COMP-2002", "1TB NVMe SSD", "Components", "Bengaluru", 28, 10, 6299.00, "FlashStore"),
        ("PRD-0009", "COMP-2003", "650W Power Supply", "Components", "Mumbai", 9, 12, 5499.00, "VoltEdge"),
        ("PRD-0010", "COMP-2004", "RTX Graphics Card", "Components", "Delhi", 6, 5, 32999.00, "PixelCore"),
        ("PRD-0011", "OFF-3001", "A4 Copy Paper Pack", "Office Supplies", "Chennai", 240, 50, 299.00, "PaperPlus"),
        ("PRD-0012", "OFF-3002", "Laser Printer Toner", "Office Supplies", "Bengaluru", 14, 15, 2199.00, "PrintWorks"),
        ("PRD-0013", "OFF-3003", "Ergonomic Office Chair", "Office Supplies", "Mumbai", 22, 8, 8999.00, "WorkSpace"),
        ("PRD-0014", "NET-4001", "Wi-Fi 6 Router", "Networking", "Delhi", 16, 10, 4999.00, "NetLink"),
        ("PRD-0015", "NET-4002", "8-Port Gigabit Switch", "Networking", "Hyderabad", 5, 10, 2799.00, "NetLink"),
        ("PRD-0016", "NET-4003", "Cat6 Ethernet Cable 10m", "Networking", "Chennai", 75, 20, 399.00, "CableHub"),
        ("PRD-0017", "ACC-5001", "Laptop Stand", "Accessories", "Bengaluru", 40, 12, 1299.00, "DeskMate"),
        ("PRD-0018", "ACC-5002", "USB-C Charging Cable", "Accessories", "Mumbai", 8, 25, 499.00, "ConnectPro"),
        ("PRD-0019", "ACC-5003", "Noise-Cancelling Headset", "Accessories", "Delhi", 19, 10, 6999.00, "AudioLab"),
        ("PRD-0020", "ACC-5004", "Portable SSD 2TB", "Accessories", "Hyderabad", 11, 8, 10999.00, "FlashStore"),
    ]
    today = date.today().isoformat()
    conn.executemany(
        """INSERT OR IGNORE INTO products
           (product_id, sku, name, category, warehouse, quantity,
            reorder_level, unit_price, supplier, updated_on)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(*item, today) for item in seed]
    )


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

    @server.tool()
    def search_customers(
        query: str,
        region: str | None = None,
        tier: str | None = None,
        limit: int = 20
    ) -> dict:
        """Search customers by ID, name, email, phone or notes.
        Optional region and tier filters. Maximum 100 results."""
        if not query.strip():
            raise ValueError("Search query cannot be empty")
        limit = max(1, min(limit, 100))
        pattern = f"%{query.strip()}%"
        sql = """
            SELECT * FROM customers
            WHERE (customer_id LIKE ? OR name LIKE ? OR email LIKE ?
                   OR phone LIKE ? OR notes LIKE ?)
        """
        params: list[Any] = [pattern] * 5
        if region:
            sql += " AND region = ?"
            params.append(region)
        if tier:
            sql += " AND tier = ?"
            params.append(tier)
        sql += " ORDER BY customer_id LIMIT ?"
        params.append(limit)
        rows = _rows(sql, tuple(params))
        return {"query": query, "customers": rows, "count": len(rows)}

    @server.tool()
    def create_customer(
        name: str,
        email: str,
        tier: str,
        region: str,
        phone: str = "",
        address: dict[str, Any] | None = None,
        notes: str = ""
    ) -> dict:
        """Create a customer record with a generated customer ID.
        Email must be unique. Address is an optional structured object."""
        if not name.strip() or not email.strip() or not tier.strip() or not region.strip():
            raise ValueError("Name, email, tier and region are required")
        with _connect() as conn:
            duplicate = conn.execute(
                "SELECT customer_id FROM customers WHERE lower(email) = lower(?)",
                (email.strip(),)
            ).fetchone()
            if duplicate:
                raise ValueError(f"Email {email!r} is already assigned to {duplicate['customer_id']}")
            existing = conn.execute(
                "SELECT customer_id FROM customers WHERE customer_id GLOB 'C[0-9]*'"
            ).fetchall()
            numbers = []
            for row in existing:
                suffix = row["customer_id"][1:]
                if suffix.isdigit():
                    numbers.append(int(suffix))
            customer_id = f"C{max(numbers, default=0) + 1:04d}"
            created_on = date.today().isoformat()
            address_json = json.dumps(address or {})
            conn.execute(
                """
                INSERT INTO customers (customer_id, name, email, tier, region,
                    created_on, phone, address, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (customer_id, name.strip(), email.strip(), tier.strip(), region.strip(),
                 created_on, phone, address_json, notes)
            )
        return {
            "customer_id": customer_id, "name": name.strip(),
            "email": email.strip(), "tier": tier.strip(),
            "region": region.strip(), "created_on": created_on, "created": True
        }

    @server.tool()
    def update_customer(
        customer_id: str,
        name: str | None = None,
        email: str | None = None,
        tier: str | None = None,
        region: str | None = None,
        phone: str | None = None,
        address: dict[str, Any] | None = None,
        notes: str | None = None
    ) -> dict:
        """Update supplied fields for an existing customer.
        Email must remain unique; address is a structured object."""
        updates: dict[str, Any] = {}
        for key, value in {
            "name": name, "email": email, "tier": tier, "region": region,
            "phone": phone, "notes": notes
        }.items():
            if value is not None:
                updates[key] = value.strip() if isinstance(value, str) else value
        if address is not None:
            updates["address"] = json.dumps(address)
        if not updates:
            raise ValueError("At least one field must be supplied for update")
        with _connect() as conn:
            existing = conn.execute(
                "SELECT customer_id FROM customers WHERE customer_id = ?",
                (customer_id,)
            ).fetchone()
            if not existing:
                raise ValueError(f"Customer {customer_id!r} not found")
            if "email" in updates:
                duplicate = conn.execute(
                    "SELECT customer_id FROM customers WHERE lower(email) = lower(?) AND customer_id != ?",
                    (updates["email"], customer_id)
                ).fetchone()
                if duplicate:
                    raise ValueError(f"Email is already assigned to {duplicate['customer_id']}")
            columns = ", ".join(f"{column} = ?" for column in updates)
            conn.execute(
                f"UPDATE customers SET {columns} WHERE customer_id = ?",
                (*updates.values(), customer_id)
            )
        return {"customer_id": customer_id, "updated_fields": list(updates), "updated": True}

    @server.tool()
    def customer_summary(customer_id: str) -> dict:
        """Summarize a customer's orders, invoices, paid amount and outstanding balance."""
        with _connect() as conn:
            customer = conn.execute(
                "SELECT customer_id, name, email, tier, region FROM customers WHERE customer_id = ?",
                (customer_id,)
            ).fetchone()
            if not customer:
                raise ValueError(f"Customer {customer_id!r} not found")
            order = conn.execute(
                "SELECT COUNT(*) AS order_count, ROUND(COALESCE(SUM(total), 0), 2) AS order_value FROM orders WHERE customer_id = ?",
                (customer_id,)
            ).fetchone()
            invoice = conn.execute(
                """
                SELECT COUNT(*) AS invoice_count,
                       ROUND(COALESCE(SUM(amount), 0), 2) AS invoiced_amount,
                       ROUND(COALESCE(SUM(CASE WHEN status = 'paid' THEN amount ELSE 0 END), 0), 2) AS paid_amount,
                       ROUND(COALESCE(SUM(CASE WHEN status != 'paid' THEN amount ELSE 0 END), 0), 2) AS outstanding_amount
                FROM invoices WHERE customer_id = ?
                """,
                (customer_id,)
            ).fetchone()
        return {
            "customer": dict(customer), "orders": dict(order),
            "invoices": dict(invoice)
        }

    @server.tool()
    def customer_order_history(customer_id: str, limit: int = 50) -> dict:
        """List a customer's orders, newest first. Maximum 200 results."""
        limit = max(1, min(limit, 200))
        with _connect() as conn:
            exists = conn.execute("SELECT 1 FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
            if not exists:
                raise ValueError(f"Customer {customer_id!r} not found")
        rows = _rows(
            "SELECT * FROM orders WHERE customer_id = ? ORDER BY placed_on DESC, order_id DESC LIMIT ?",
            (customer_id, limit)
        )
        return {"customer_id": customer_id, "orders": rows, "count": len(rows)}

    @server.tool()
    def customer_invoice_history(
        customer_id: str,
        status: str | None = None,
        limit: int = 50
    ) -> dict:
        """List a customer's invoices, newest first, with an optional status filter."""
        if status and status not in ("paid", "unpaid", "overdue"):
            raise ValueError("Invalid invoice status")
        limit = max(1, min(limit, 200))
        with _connect() as conn:
            exists = conn.execute("SELECT 1 FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
            if not exists:
                raise ValueError(f"Customer {customer_id!r} not found")
        sql = "SELECT * FROM invoices WHERE customer_id = ?"
        params: list[Any] = [customer_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY issued_on DESC, invoice_id DESC LIMIT ?"
        params.append(limit)
        rows = _rows(sql, tuple(params))
        return {"customer_id": customer_id, "invoices": rows, "count": len(rows)}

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

    @server.tool()
    def list_outbox(limit: int = 50) -> dict:
        """List recent messages queued in the local demo outbox. Maximum 200."""
        limit = max(1, min(limit, 200))
        entries: list[dict[str, Any]] = []
        if OUTBOX_PATH.exists():
            with OUTBOX_PATH.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                        if isinstance(item, dict):
                            entries.append(item)
                    except json.JSONDecodeError:
                        continue
        entries.reverse()
        return {"messages": entries[:limit], "count": min(len(entries), limit), "total_messages": len(entries)}

    @server.tool()
    def search_outbox(query: str, limit: int = 50) -> dict:
        """Search queued messages by recipient, subject or body. Maximum 200 results."""
        if not query.strip():
            raise ValueError("Search query cannot be empty")
        limit = max(1, min(limit, 200))
        pattern = query.strip().casefold()
        matches: list[dict[str, Any]] = []
        if OUTBOX_PATH.exists():
            with OUTBOX_PATH.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    searchable = " ".join(str(item.get(key, "")) for key in ("to", "subject", "body"))
                    if pattern in searchable.casefold():
                        matches.append(item)
        matches.reverse()
        return {"query": query, "messages": matches[:limit], "count": min(len(matches), limit), "total_matches": len(matches)}

    @server.tool()
    def outbox_summary() -> dict:
        """Summarize queued demo messages by recipient and total message count."""
        entries: list[dict[str, Any]] = []
        if OUTBOX_PATH.exists():
            with OUTBOX_PATH.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                        if isinstance(item, dict):
                            entries.append(item)
                    except json.JSONDecodeError:
                        continue
        recipients: dict[str, int] = {}
        for item in entries:
            recipient = str(item.get("to", ""))
            recipients[recipient] = recipients.get(recipient, 0) + 1
        return {
            "total_messages": len(entries),
            "unique_recipients": len(recipients),
            "messages_by_recipient": recipients,
            "latest_message_at": entries[-1].get("ts") if entries else None
        }

    return server


# ── Inventory Server ──────────────────────────────────────────────────────────

def inventory() -> MCPServer:
    server = MCPServer(
        "inventory",
        instructions="Product catalogue, warehouse stock levels and inventory operations (SQLite)."
    )

    @server.tool()
    def list_inventory(
        category: str | None = None,
        warehouse: str | None = None,
        low_stock_only: bool = False,
        limit: int = 100
    ) -> dict:
        """List inventory products with stock levels and reorder thresholds.
        Optional category, warehouse and low-stock filters. Maximum 200 products."""
        limit = max(1, min(limit, 200))
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if warehouse:
            clauses.append("warehouse = ?")
            params.append(warehouse)
        if low_stock_only:
            clauses.append("quantity <= reorder_level")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        rows = _rows(
            f"SELECT * FROM products{where} ORDER BY product_id LIMIT ?",
            tuple(params)
        )
        return {"products": rows, "count": len(rows)}

    @server.tool()
    def get_product(product_id: str) -> dict:
        """Get full inventory details for one product by product ID, e.g. PRD-0001."""
        rows = _rows("SELECT * FROM products WHERE product_id = ?", (product_id,))
        if not rows:
            raise ValueError(f"Product {product_id!r} not found")
        return rows[0]

    @server.tool()
    def search_products(
        query: str,
        category: str | None = None,
        warehouse: str | None = None,
        limit: int = 50
    ) -> dict:
        """Search products by product ID, SKU, name, category or supplier.
        Optional category and warehouse filters. Maximum 200 results."""
        if not query.strip():
            raise ValueError("Search query cannot be empty")
        limit = max(1, min(limit, 200))
        pattern = f"%{query.strip()}%"
        sql = """SELECT * FROM products
                 WHERE (product_id LIKE ? OR sku LIKE ? OR name LIKE ?
                        OR category LIKE ? OR supplier LIKE ?)"""
        params: list[Any] = [pattern] * 5
        if category:
            sql += " AND category = ?"
            params.append(category)
        if warehouse:
            sql += " AND warehouse = ?"
            params.append(warehouse)
        sql += " ORDER BY product_id LIMIT ?"
        params.append(limit)
        rows = _rows(sql, tuple(params))
        return {"query": query, "products": rows, "count": len(rows)}

    @server.tool()
    def low_stock_alerts(
        warehouse: str | None = None,
        limit: int = 100
    ) -> dict:
        """Find products at or below their reorder level, optionally by warehouse."""
        limit = max(1, min(limit, 200))
        sql = "SELECT * FROM products WHERE quantity <= reorder_level"
        params: list[Any] = []
        if warehouse:
            sql += " AND warehouse = ?"
            params.append(warehouse)
        sql += " ORDER BY (reorder_level - quantity) DESC, product_id LIMIT ?"
        params.append(limit)
        rows = _rows(sql, tuple(params))
        return {
            "alerts": rows,
            "count": len(rows),
            "warehouse": warehouse or "all"
        }

    @server.tool()
    def inventory_summary(warehouse: str | None = None) -> dict:
        """Summarize SKU count, units on hand, stock value and low-stock products."""
        where = " WHERE warehouse = ?" if warehouse else ""
        params = (warehouse,) if warehouse else ()
        with _connect() as conn:
            totals = conn.execute(
                f"""SELECT COUNT(*) AS sku_count,
                           COALESCE(SUM(quantity), 0) AS units_on_hand,
                           ROUND(COALESCE(SUM(quantity * unit_price), 0), 2) AS stock_value,
                           SUM(CASE WHEN quantity <= reorder_level THEN 1 ELSE 0 END) AS low_stock_count
                    FROM products{where}""",
                params
            ).fetchone()
            by_warehouse = conn.execute(
                """SELECT warehouse, COUNT(*) AS sku_count,
                          SUM(quantity) AS units_on_hand,
                          ROUND(SUM(quantity * unit_price), 2) AS stock_value
                   FROM products""" + where + " GROUP BY warehouse ORDER BY warehouse",
                params
            ).fetchall()
        return {
            "warehouse": warehouse or "all",
            "totals": dict(totals),
            "by_warehouse": [dict(row) for row in by_warehouse]
        }

    @server.tool()
    def update_stock(
        product_id: str,
        quantity: int,
        reason: str = "manual stock count"
    ) -> dict:
        """Set the exact on-hand quantity for a product after a stock count.
        Quantity cannot be negative."""
        if quantity < 0:
            raise ValueError("Quantity cannot be negative")
        with _connect() as conn:
            row = conn.execute(
                "SELECT product_id, quantity FROM products WHERE product_id = ?",
                (product_id,)
            ).fetchone()
            if not row:
                raise ValueError(f"Product {product_id!r} not found")
            previous = row["quantity"]
            conn.execute(
                "UPDATE products SET quantity = ?, updated_on = ? WHERE product_id = ?",
                (quantity, date.today().isoformat(), product_id)
            )
        return {
            "product_id": product_id,
            "previous_quantity": previous,
            "quantity": quantity,
            "change": quantity - previous,
            "reason": reason,
            "updated": True
        }

    @server.tool()
    def adjust_stock(
        product_id: str,
        change: int,
        reason: str
    ) -> dict:
        """Increase or decrease on-hand stock by a signed quantity.
        Rejects adjustments that would make stock negative."""
        if change == 0:
            raise ValueError("Stock change must not be zero")
        with _connect() as conn:
            row = conn.execute(
                "SELECT quantity FROM products WHERE product_id = ?",
                (product_id,)
            ).fetchone()
            if not row:
                raise ValueError(f"Product {product_id!r} not found")
            previous = row["quantity"]
            updated_quantity = previous + change
            if updated_quantity < 0:
                raise ValueError("Adjustment would make stock negative")
            conn.execute(
                "UPDATE products SET quantity = ?, updated_on = ? WHERE product_id = ?",
                (updated_quantity, date.today().isoformat(), product_id)
            )
        return {
            "product_id": product_id,
            "previous_quantity": previous,
            "change": change,
            "quantity": updated_quantity,
            "reason": reason,
            "updated": True
        }

    @server.tool()
    def create_product(
        sku: str,
        name: str,
        category: str,
        warehouse: str,
        quantity: int,
        reorder_level: int,
        unit_price: float,
        supplier: str = ""
    ) -> dict:
        """Create a product in the inventory catalogue with a generated product ID."""
        if not all(value.strip() for value in (sku, name, category, warehouse)):
            raise ValueError("SKU, name, category and warehouse are required")
        if quantity < 0 or reorder_level < 0:
            raise ValueError("Quantity and reorder level cannot be negative")
        if unit_price < 0:
            raise ValueError("Unit price cannot be negative")
        with _connect() as conn:
            duplicate = conn.execute(
                "SELECT product_id FROM products WHERE lower(sku) = lower(?)",
                (sku.strip(),)
            ).fetchone()
            if duplicate:
                raise ValueError(f"SKU {sku!r} already exists")
            existing = conn.execute(
                "SELECT product_id FROM products WHERE product_id GLOB 'PRD-[0-9]*'"
            ).fetchall()
            numbers = []
            for row in existing:
                suffix = row["product_id"].replace("PRD-", "", 1)
                if suffix.isdigit():
                    numbers.append(int(suffix))
            product_id = f"PRD-{max(numbers, default=0) + 1:04d}"
            updated_on = date.today().isoformat()
            conn.execute(
                """INSERT INTO products
                   (product_id, sku, name, category, warehouse, quantity,
                    reorder_level, unit_price, supplier, updated_on)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (product_id, sku.strip(), name.strip(), category.strip(), warehouse.strip(),
                 quantity, reorder_level, round(unit_price, 2), supplier.strip(), updated_on)
            )
        return {
            "product_id": product_id,
            "sku": sku.strip(),
            "name": name.strip(),
            "warehouse": warehouse.strip(),
            "quantity": quantity,
            "created": True
        }

    return server


DOMAINS = {
    "billing": billing,
    "orders": orders,
    "crm": crm,
    "outbox": outbox,
    "inventory": inventory
}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in DOMAINS:
        sys.exit(
            f"usage: python -m demo_servers.company_server "
            f"[{'|'.join(DOMAINS)}]"
        )

    DOMAINS[sys.argv[1]]().run()
