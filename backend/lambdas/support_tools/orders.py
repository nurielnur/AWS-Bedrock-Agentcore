"""Tool: get_order_status. Look up an order, including the reason when it is delayed."""

import re

from .common import ToolError, cents_to_dollars, require_customer_id, require_str, table, to_plain, tool_handler
from .faults import inject_faults

ORDER_ID = re.compile(r"[A-Z0-9-]{1,32}")


def normalize_order_id(value: str) -> str:
    # Customers write "order 123", "#123" or "ORD-123"; the canonical id is "123".
    value = value.strip().upper().lstrip("#")
    return value.removeprefix("ORD-").removeprefix("ORDER-")


def owned_order(item: dict | None, order_id: str, customer_id: str) -> dict:
    """Return the order if it belongs to the caller. Someone else's order gets the same answer
    as a missing one, so order IDs of other customers cannot be discovered."""
    if not item or item.get("customer_id") != customer_id:
        raise ToolError("ORDER_NOT_FOUND", f"No order found with ID {order_id}.")
    return item


def public_order(item: dict) -> dict:
    order = to_plain(item)
    total_cents = order.pop("total_cents")
    refunded_cents = order.pop("refunded_cents", 0)
    return {
        **order,
        "total": cents_to_dollars(total_cents),
        "refunded": cents_to_dollars(refunded_cents),
        "refundable_remaining": cents_to_dollars(total_cents - refunded_cents),
        "currency": "USD",
    }


@inject_faults  # outermost: injected timeouts/crashes bypass the error wrapper (see faults.py)
@tool_handler
def handler(event: dict, context) -> dict:
    order_id = require_str(event, "order_id", pattern=ORDER_ID, max_len=32, normalize=normalize_order_id)
    customer_id = require_customer_id(event)
    item = table("ORDERS_TABLE").get_item(Key={"order_id": order_id}).get("Item")
    return {"status": "ok", "order": public_order(owned_order(item, order_id, customer_id))}
