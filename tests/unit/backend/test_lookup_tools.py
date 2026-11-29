"""get_order_status, get_customer_info, check_warranty, and the shared error handling."""

from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from conftest import fail_aws_operation, lambda_context

OWNER = "CUST-001"  # owns orders 123, 124, 126 and 127 in the seed data

from support_tools import customers, orders, warranty


# --- get_order_status ------------------------------------------------------------------

@pytest.mark.parametrize("order_id", ["123", "ORD-123", "#123", " order-123 "])
def test_delayed_order_explains_the_delay(ddb, order_id):
    result = orders.handler({"order_id": order_id, "customer_id": OWNER}, lambda_context())
    assert result["status"] == "ok"
    order = result["order"]
    assert order["order_id"] == "123"
    assert order["status"] == "DELAYED"
    assert "weather" in order["delay_reason"].lower()
    assert order["total"] == 249.99
    assert order["refundable_remaining"] == 249.99
    assert "total_cents" not in order


def test_unknown_order(ddb):
    result = orders.handler({"order_id": "999", "customer_id": OWNER}, lambda_context())
    assert result == {"status": "error", "error": {
        "code": "ORDER_NOT_FOUND", "message": "No order found with ID 999.", "retryable": False}}


@pytest.mark.parametrize("event", [{}, {"order_id": ""}, {"order_id": 123}, {"order_id": "12 3"}, "not-a-dict"])
def test_invalid_order_input(ddb, event):
    assert orders.handler(event, lambda_context())["error"]["code"] == "INVALID_PARAMETER"


# --- get_customer_info -----------------------------------------------------------------

def test_customer_lookup(ddb):
    result = customers.handler({"customer_id": "cust-001"}, lambda_context())
    assert result["status"] == "ok"
    assert result["customer"]["name"] == "Alex Johnson"
    assert "123" in result["customer"]["order_ids"]


def test_unknown_customer(ddb):
    assert customers.handler({"customer_id": "CUST-999"}, lambda_context())["error"]["code"] == "CUSTOMER_NOT_FOUND"


@pytest.mark.parametrize("customer_id", ["", "123", "CUST-1", "CUST-001; DROP"])
def test_invalid_customer_id(ddb, customer_id):
    assert customers.handler({"customer_id": customer_id}, lambda_context())["error"]["code"] == "INVALID_PARAMETER"


# --- check_warranty --------------------------------------------------------------------

def test_warranty_lookup():
    result = warranty.handler({"product_id": "prod-002"}, lambda_context())
    assert result["status"] == "ok" and result["warranty"]["product"] == "Smart Watch"


def test_unknown_product():
    assert warranty.handler({"product_id": "PROD-999"}, lambda_context())["error"]["code"] == "PRODUCT_NOT_FOUND"


# --- shared error handling -------------------------------------------------------------

def _client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "boom"}}, "GetItem")


def test_throttling_is_reported_as_retryable(ddb):
    with fail_aws_operation("GetItem", _client_error("ThrottlingException")):
        result = orders.handler({"order_id": "123", "customer_id": OWNER}, lambda_context())
    assert result["error"] == {"code": "DEPENDENCY_ERROR",
                               "message": "A backend service failed. Please try again later.", "retryable": True}


def test_access_denied_is_not_retryable(ddb):
    with fail_aws_operation("GetItem", _client_error("AccessDeniedException")):
        result = orders.handler({"order_id": "123", "customer_id": OWNER}, lambda_context())
    assert result["error"]["code"] == "DEPENDENCY_ERROR"
    assert result["error"]["retryable"] is False


def test_connection_failure_is_retryable(ddb):
    with fail_aws_operation("GetItem", EndpointConnectionError(endpoint_url="https://dynamodb")):
        result = orders.handler({"order_id": "123", "customer_id": OWNER}, lambda_context())
    assert result["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
    assert result["error"]["retryable"] is True


def test_unexpected_error_does_not_leak_details(ddb):
    with patch.object(orders, "public_order", side_effect=RuntimeError("secret internal detail")):
        result = orders.handler({"order_id": "123", "customer_id": OWNER}, lambda_context())
    assert result["error"]["code"] == "INTERNAL_ERROR"
    assert "secret" not in str(result)


def test_missing_table_configuration(ddb, monkeypatch):
    monkeypatch.delenv("ORDERS_TABLE")
    assert orders.handler({"order_id": "123", "customer_id": OWNER}, lambda_context())["error"]["code"] == "CONFIGURATION_ERROR"


# --- per-customer isolation ------------------------------------------------------------

def test_another_customers_order_looks_like_a_missing_one(ddb):
    """Order 125 belongs to CUST-002: CUST-001 gets the same answer as for an unknown order."""
    mine = orders.handler({"order_id": "999", "customer_id": OWNER}, lambda_context())
    theirs = orders.handler({"order_id": "125", "customer_id": OWNER}, lambda_context())
    assert theirs["error"]["code"] == "ORDER_NOT_FOUND"
    assert theirs["error"]["message"] == mine["error"]["message"].replace("999", "125")


def test_order_owner_can_read_their_order(ddb):
    assert orders.handler({"order_id": "125", "customer_id": "CUST-002"}, lambda_context())["status"] == "ok"


@pytest.mark.parametrize("customer_id", [None, "", "CUST-1", "someone"])
def test_order_lookup_requires_a_valid_customer_id(ddb, customer_id):
    event = {"order_id": "123", **({} if customer_id is None else {"customer_id": customer_id})}
    assert orders.handler(event, lambda_context())["error"]["code"] == "INVALID_PARAMETER"
