"""Tool: check_warranty. Warranty status for a product (static catalog)."""

import re

from .common import ToolError, require_str, tool_handler

PRODUCT_ID = re.compile(r"PROD-\d{3}")

WARRANTIES = {
    "PROD-001": {"product": "Wireless Headphones", "warranty_months": 12, "status": "active", "expires": "2027-03-01"},
    "PROD-002": {"product": "Smart Watch", "warranty_months": 24, "status": "active", "expires": "2028-01-15"},
    "PROD-003": {"product": "Laptop Stand", "warranty_months": 6, "status": "expired", "expires": "2026-01-01"},
    "PROD-004": {"product": "USB-C Hub", "warranty_months": 12, "status": "active", "expires": "2027-06-20"},
    "PROD-005": {"product": "Mechanical Keyboard", "warranty_months": 24, "status": "active", "expires": "2028-04-10"},
}


@tool_handler
def handler(event: dict, context) -> dict:
    product_id = require_str(event, "product_id", pattern=PRODUCT_ID, max_len=8,
                             normalize=lambda v: v.strip().upper())
    warranty = WARRANTIES.get(product_id)
    if not warranty:
        raise ToolError("PRODUCT_NOT_FOUND", f"No warranty found for product {product_id}.")
    return {"status": "ok", "warranty": {"product_id": product_id, **warranty}}
