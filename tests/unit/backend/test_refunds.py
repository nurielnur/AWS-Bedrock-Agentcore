"""refund_customer: limits, validation and idempotency."""

from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from conftest import lambda_context

from support_tools import refunds


def refund(**overrides):
    event = {"order_id": "123", "amount": 50, "reason": "Arrived damaged", "idempotency_key": "operation-123"}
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
    real_get = ddb.Table("refunds").get_item
    calls = {"n": 0}

    def first_read_misses(*args, **kwargs):
        calls["n"] += 1
        return {} if calls["n"] == 1 else real_get(*args, **kwargs)

    with patch("boto3.resources.factory.dynamodb.Table.get_item", autospec=True) as get_item:
        def side_effect(self, *args, **kwargs):
            if self.name == "refunds":
                return first_read_misses(*args, **kwargs)
            return ddb.Table(self.name).meta.client.get_item(TableName=self.name, **_low_level(kwargs)) and \
                {"Item": ddb.Table(self.name).get_item(**kwargs).get("Item")}
        get_item.side_effect = side_effect
        result = refund()

    assert result["status"] == "ok"
    assert result["idempotent_replay"] is True
    assert result["refund"]["refund_id"] == winner["refund"]["refund_id"]
    assert refund_count(ddb) == 1
    assert refunded_cents(ddb) == 5000


def _low_level(kwargs):
    from boto3.dynamodb.types import TypeSerializer
    s = TypeSerializer()
    out = dict(kwargs)
    out["Key"] = {k: s.serialize(v) for k, v in kwargs["Key"].items()}
    return out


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
    with patch.object(ddb.meta.client.__class__, "transact_write_items", side_effect=error):
        result = refund()
    assert result["error"]["code"] == "CONCURRENT_UPDATE"
    assert result["error"]["retryable"] is True
