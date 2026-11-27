"""Tool: get_customer_info. Look up a customer profile by customer ID."""

import re

from .common import ToolError, require_str, table, to_plain, tool_handler

CUSTOMER_ID = re.compile(r"CUST-\d{3,10}")


@tool_handler
def handler(event: dict, context) -> dict:
    customer_id = require_str(event, "customer_id", pattern=CUSTOMER_ID, max_len=15,
                              normalize=lambda v: v.strip().upper())
    item = table("CUSTOMERS_TABLE").get_item(Key={"customer_id": customer_id}).get("Item")
    if not item:
        raise ToolError("CUSTOMER_NOT_FOUND", f"No customer found with ID {customer_id}.")
    return {"status": "ok", "customer": to_plain(item)}
