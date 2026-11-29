"""Tool: get_customer_info. Look up a customer profile by customer ID."""

from .common import ToolError, require_customer_id, table, to_plain, tool_handler


@tool_handler
def handler(event: dict, context) -> dict:
    # The Gateway policy only allows the caller's own customer_id (see common.require_customer_id).
    customer_id = require_customer_id(event)
    item = table("CUSTOMERS_TABLE").get_item(Key={"customer_id": customer_id}).get("Item")
    if not item:
        raise ToolError("CUSTOMER_NOT_FOUND", f"No customer found with ID {customer_id}.")
    return {"status": "ok", "customer": to_plain(item)}
