"""refund_customer: limits, validation and idempotency."""

from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from conftest import fail_aws_operation, lambda_context

OWNER = "CUST-001"  # owns orders 123, 124, 126 and 127 in the seed data

from support_tools import refunds


def refund(**overrides):
    event = {"order_id": "123", "amount": 50, "reason": "Arrived damaged", "idempotency_key": "operation-123",
             "customer_id": OWNER}
    event.update(overrides)
    return refunds.handler(event, lambda_context("RefundCustomer___refund_customer"))


def refunded_cents(ddb, order_id="123"):
    return int(ddb.Table("orders").get_item(Key={"order_id": order_id})["Item"]["refunded_cents"])


def refund_count(ddb):
    return ddb.Table("refunds").scan()["Count"]


# --- happy path ------------------------------------------------------------------------

def test_refund_is_created_and_order_total_updated(ddb):
    result = refund()
    assert result["status"] == "ok"
    assert result["idempotent_replay"] is False
    assert result["refund"]["amount"] == 50
    assert result["refund"]["refund_id"].startswith("RF-")
    assert refunded_cents(ddb) == 5000
    assert refund_count(ddb) == 1


def test_order_id_is_normalized(ddb):
    assert refund(order_id="ORD-123")["refund"]["order_id"] == "123"


# --- idempotency (requirement: retry does not create a duplicate refund) ----------------

def test_retry_with_same_key_returns_existing_refund_without_duplicating(ddb):
    first = refund()
    second = refund()
    third = refund()

    assert second["status"] == third["status"] == "ok"
    assert second["idempotent_replay"] is True and third["idempotent_replay"] is True
    assert second["refund"]["refund_id"] == first["refund"]["refund_id"] == third["refund"]["refund_id"]
    assert refund_count(ddb) == 1
    assert refunded_cents(ddb) == 5000, "order must be charged only once"


def test_same_key_with_different_parameters_is_rejected(ddb):
    refund(amount=50)
    result = refund(amount=60)
    assert result["status"] == "error"
    assert result["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert refunded_cents(ddb) == 5000
    assert refund_count(ddb) == 1


def test_different_keys_create_separate_refunds(ddb):
    a = refund(idempotency_key="operation-1", amount=20)
    b = refund(idempotency_key="operation-2", amount=30)
    assert a["refund"]["refund_id"] != b["refund"]["refund_id"]
    assert refunded_cents(ddb) == 5000
    assert refund_count(ddb) == 2


def test_concurrent_request_with_same_key_returns_winner(ddb):
    """Simulate losing the race: the fast-path read sees nothing, then the transaction
    finds the key already written by a concurrent request."""
    winner = refund()
    real_get_refund = refunds._get_refund
    lookups = []

    def first_lookup_misses(table, key):
        lookups.append(key)
        return None if len(lookups) == 1 else real_get_refund(table, key)

    with patch.object(refunds, "_get_refund", side_effect=first_lookup_misses):
        result = refund()

    assert len(lookups) == 2, "the transaction must have run and been cancelled"
    assert result["status"] == "ok"
    assert result["idempotent_replay"] is True
    assert result["refund"]["refund_id"] == winner["refund"]["refund_id"]
    assert refund_count(ddb) == 1
    assert refunded_cents(ddb) == 5000


# --- limits (defense in depth behind the Cedar policy) ---------------------------------

def test_exactly_1000_is_allowed(ddb):
    result = refund(order_id="126", amount=1000)
    assert result["status"] == "ok"


@pytest.mark.parametrize("amount", [1001, 5000])
def test_over_1000_is_rejected_even_if_policy_is_bypassed(ddb, amount):
    result = refund(order_id="126", amount=amount)
    assert result["status"] == "error"
    assert result["error"]["code"] == "INVALID_PARAMETER"
    assert refund_count(ddb) == 0


@pytest.mark.parametrize("amount", [0, -5, 10.5, "100", True, None])
def test_invalid_amounts_are_rejected(ddb, amount):
    result = refund(amount=amount)
    assert result["error"]["code"] == "INVALID_PARAMETER"
    assert result["error"]["retryable"] is False


def test_refund_cannot_exceed_order_total(ddb):
    result = refund(order_id="124", amount=80)  # order total $79.99
    assert result["error"]["code"] == "REFUND_EXCEEDS_ORDER_TOTAL"


def test_cumulative_refunds_cannot_exceed_order_total(ddb):
    assert refund(order_id="124", amount=70, idempotency_key="k1")["status"] == "ok"
    result = refund(order_id="124", amount=10, idempotency_key="k2")  # 70 + 10 > 79.99
    assert result["error"]["code"] == "REFUND_EXCEEDS_ORDER_TOTAL"
    assert refunded_cents(ddb, "124") == 7000


def test_cancelled_order_is_not_refundable(ddb):
    assert refund(order_id="127", amount=10)["error"]["code"] == "ORDER_NOT_REFUNDABLE"


def test_unknown_order(ddb):
    assert refund(order_id="999")["error"]["code"] == "ORDER_NOT_FOUND"


@pytest.mark.parametrize("field,value", [
    ("reason", ""), ("reason", "x" * 501), ("idempotency_key", ""), ("idempotency_key", "has space"),
    ("idempotency_key", "k" * 65), ("order_id", None),
])
def test_invalid_fields_are_rejected(ddb, field, value):
    assert refund(**{field: value})["error"]["code"] == "INVALID_PARAMETER"


def test_concurrent_order_update_is_retryable(ddb):
    """If another refund changes the order between our read and our write, the
    optimistic lock fails and the caller is told it can retry."""
    error = ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "x"},
                         "CancellationReasons": [{"Code": "None"}, {"Code": "ConditionalCheckFailed"}]},
                        "TransactWriteItems")
    with fail_aws_operation("TransactWriteItems", error):
        result = refund()
    assert result["error"]["code"] == "CONCURRENT_UPDATE"
    assert result["error"]["retryable"] is True


# --- per-customer isolation ------------------------------------------------------------

def test_cannot_refund_another_customers_order(ddb):
    result = refund(order_id="125", customer_id=OWNER)  # 125 belongs to CUST-002
    assert result["error"]["code"] == "ORDER_NOT_FOUND"
    assert refunded_cents(ddb, "125") == 0
    assert refund_count(ddb) == 0


def test_refund_record_is_attributed_to_the_caller(ddb):
    refund()
    record = ddb.Table("refunds").get_item(Key={"idempotency_key": "operation-123"})["Item"]
    assert record["customer_id"] == OWNER


def test_another_customers_idempotency_key_reveals_nothing(ddb):
    """CUST-002 refunds their order 125; CUST-001 replaying the same key and parameters must not
    see that refund."""
    theirs = refund(order_id="125", customer_id="CUST-002", idempotency_key="shared-key")
    assert theirs["status"] == "ok"
    replay = refund(order_id="125", customer_id=OWNER, idempotency_key="shared-key")
    assert replay["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert "refund" not in replay


def test_refund_requires_a_customer_id(ddb):
    event = {"order_id": "123", "amount": 5, "reason": "x", "idempotency_key": "k"}
    assert refunds.handler(event, lambda_context())["error"]["code"] == "INVALID_PARAMETER"
