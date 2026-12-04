
def _get_records(data):
    if not isinstance(data, dict):
        return []

    for key in ("invoices", "orders", "customers", "products", "items", "results"):
        value = data.get(key)
        if isinstance(value, list):
            return value

    return []


def _uniform_field(records, field):
    if not records or not all(isinstance(record, dict) for record in records):
        return None

    values = [record.get(field) for record in records]

    if all(value == values[0] for value in values):
        return values[0]

    return None


def _contains_field(records, field, expected_value):
    return any(
        isinstance(record, dict) and record.get(field) == expected_value
        for record in records
    )


def normalize_result(server_id, tool_name, raw, expected=None, arguments=None):
    """
    Normalize raw MCP responses for benchmark correctness validation.
    """
    expected = expected or {}

    if not isinstance(raw, dict):
        return {"value": raw}

    # Billing: revenue summary
    if server_id == "billing" and tool_name == "revenue_summary":
        breakdown = [
            {
                "status": item.get("status"),
                "invoice_count": item.get("invoice_count"),
                "total_amount": item.get("total_amount")
            }
            for item in raw.get("breakdown", [])
            if isinstance(item, dict)
        ]

        return {
            "group_count": raw.get("group_count"),
            "breakdown": breakdown
        }

    # Billing: invoice listing
    if server_id == "billing" and tool_name == "list_invoices":
        records = _get_records(raw)

        return {
            "count": raw.get("count"),
            "total_amount": raw.get("total_amount"),
            "status": _uniform_field(records, "status"),
            "customer_id": _uniform_field(records, "customer_id")
        }

    # Billing: invoice search
    if server_id == "billing" and tool_name == "search_invoices":
        records = _get_records(raw)
        normalized = {"count": raw.get("count")}

        field_map = {
            "invoice_id": "invoice_id",
            "status": "status",
            "matching_customer": "customer_name"
        }

        for output_field, record_field in field_map.items():
            if output_field in expected:
                value = expected[output_field]
                normalized[output_field] = (
                    value if _contains_field(records, record_field, value)
                    else None
                )

        return normalized

    # Orders: order statistics
    if server_id == "orders" and tool_name == "order_statistics":
        breakdown = [
            {
                "status": item.get("status"),
                "order_count": item.get("order_count"),
                "total_value": item.get("total_value")
            }
            for item in raw.get("by_status", [])
            if isinstance(item, dict)
        ]

        return {
            "total_orders": raw.get("total_orders"),
            "total_value": raw.get("total_value"),
            "by_status": breakdown
        }

    # Orders: listing
    if server_id == "orders" and tool_name == "list_orders":
        records = _get_records(raw)

        return {
            "count": raw.get("count"),
            "status": _uniform_field(records, "status")
        }

    # Orders: search
    if server_id == "orders" and tool_name == "search_orders":
        records = _get_records(raw)
        normalized = {"count": raw.get("count")}

        if "order_id" in expected:
            value = expected["order_id"]
            normalized["order_id"] = (
                value if _contains_field(records, "order_id", value)
                else None
            )

        return normalized

    # CRM: customer summary
    if server_id == "crm" and tool_name == "customer_summary":
        customer = raw.get("customer") or {}
        orders = raw.get("orders") or {}
        invoices = raw.get("invoices") or {}

        return {
            "customer_id": customer.get("customer_id"),
            "order_count": orders.get("order_count"),
            "order_value": orders.get("order_value"),
            "invoice_count": invoices.get("invoice_count"),
            "invoiced_amount": invoices.get("invoiced_amount"),
            "paid_amount": invoices.get("paid_amount"),
            "outstanding_amount": invoices.get("outstanding_amount")
        }

    # CRM: customer listing
    if server_id == "crm" and tool_name == "list_customers":
        records = _get_records(raw)

        return {
            "count": raw.get("count"),
            "region": _uniform_field(records, "region"),
            "tier": _uniform_field(records, "tier")
        }

    # CRM: customer search
    if server_id == "crm" and tool_name == "search_customers":
        records = _get_records(raw)
        normalized = {"count": raw.get("count")}

        if "matching_customer_id" in expected:
            value = expected["matching_customer_id"]
            normalized["matching_customer_id"] = (
                value if _contains_field(records, "customer_id", value)
                else None
            )

        return normalized

    # CRM: customer invoice history
    if server_id == "crm" and tool_name == "customer_invoice_history":
        records = _get_records(raw)

        return {
            "count": raw.get("count"),
            "customer_id": raw.get("customer_id"),
            "status": _uniform_field(records, "status")
        }

    # Inventory: inventory summary
    if server_id == "inventory" and tool_name == "inventory_summary":
        totals = raw.get("totals") or {}

        return {
            "warehouse": raw.get("warehouse"),
            "sku_count": totals.get("sku_count"),
            "units_on_hand": totals.get("units_on_hand"),
            "stock_value": totals.get("stock_value"),
            "low_stock_count": totals.get("low_stock_count")
        }

    # Inventory: product listing
    if server_id == "inventory" and tool_name == "list_inventory":
        records = _get_records(raw)

        return {
            "count": raw.get("count"),
            "category": _uniform_field(records, "category"),
            "warehouse": _uniform_field(records, "warehouse")
        }

    # Inventory: product search
    if server_id == "inventory" and tool_name == "search_products":
        records = _get_records(raw)
        normalized = {"count": raw.get("count")}

        if "product_id" in expected:
            value = expected["product_id"]
            normalized["product_id"] = (
                value if _contains_field(records, "product_id", value)
                else None
            )

        return normalized

    return raw
