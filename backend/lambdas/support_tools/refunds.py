"""Tool: refund_customer. Idempotent refund for an order.

Idempotency
-----------
Every request carries an `idempotency_key` (e.g. "operation-123"). The refund and the
order's running refunded total are written in ONE DynamoDB transaction:

  1. Put the refund record    IF no record exists for this idempotency_key
  2. Update the order total   IF refunded_cents is still the value we read (optimistic lock)

- Retry with the same key and same parameters -> the stored result is returned
  (`idempotent_replay: true`); no second refund is created and the order is not charged twice.
- Same key with different parameters -> IDEMPOTENCY_KEY_REUSED (rejected, never applied).
- Two concurrent requests with the same key -> exactly one transaction wins; the
  other sees the condition failure and returns the winner's result.

Limits (defense in depth; the Gateway Cedar policy is the primary control):
- 1 <= amount <= MAX_REFUND_DOLLARS (default 1000)
- total refunds for an order can never exceed the order total
- the order must belong to the caller (`customer_id`, matched to the token by Cedar)
"""

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone

from botocore.exceptions import ClientError

from .common import (
    ToolError,
    cents_to_dollars,
    log_event,
    require_customer_id,
    require_int,
    require_str,
    table,
    to_plain,
    tool_handler,
)
from .orders import ORDER_ID, normalize_order_id, owned_order

IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{1,64}")
REFUNDABLE_STATUSES = {"DELIVERED", "DELAYED", "SHIPPED", "PROCESSING"}


def max_refund_dollars() -> int:
    return int(os.environ.get("MAX_REFUND_DOLLARS", "1000"))


def request_fingerprint(order_id: str, amount: int, reason: str) -> str:
    canonical = json.dumps({"order_id": order_id, "amount": amount, "reason": reason}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _public_refund(record: dict) -> dict:
    record = to_plain(record)
    return {
        "refund_id": record["refund_id"],
        "order_id": record["order_id"],
        "amount": cents_to_dollars(record["amount_cents"]),
        "currency": "USD",
        "reason": record["reason"],
        "status": record["status"],
        "created_at": record["created_at"],
        "idempotency_key": record["idempotency_key"],
    }


def _get_refund(refunds_table, key: str) -> dict | None:
    return refunds_table.get_item(Key={"idempotency_key": key}, ConsistentRead=True).get("Item")


def _replay(existing: dict, fingerprint: str, key: str, customer_id: str) -> dict:
    # Another customer's key is treated like a reused key, so it reveals nothing about their refund.
    if existing.get("request_fingerprint") != fingerprint or existing.get("customer_id") != customer_id:
        raise ToolError(
            "IDEMPOTENCY_KEY_REUSED",
            f"Idempotency key {key!r} was already used for a different refund request. "
            "Use a new key for a new refund.",
        )
    log_event(20, "idempotent replay", idempotency_key=key, refund_id=existing.get("refund_id"))
    return {"status": "ok", "idempotent_replay": True, "refund": _public_refund(existing),
            "message": "This refund was already processed; returning the existing result."}


@tool_handler
def handler(event: dict, context) -> dict:
    order_id = require_str(event, "order_id", pattern=ORDER_ID, max_len=32, normalize=normalize_order_id)
    amount = require_int(event, "amount", minimum=1, maximum=max_refund_dollars())
    reason = require_str(event, "reason", max_len=500)
    key = require_str(event, "idempotency_key", pattern=IDEMPOTENCY_KEY, max_len=64)
    customer_id = require_customer_id(event)
    fingerprint = request_fingerprint(order_id, amount, reason)

    refunds, orders = table("REFUNDS_TABLE"), table("ORDERS_TABLE")

    # Fast path: a retry of an operation that already succeeded.
    existing = _get_refund(refunds, key)
    if existing:
        return _replay(existing, fingerprint, key, customer_id)

    order = owned_order(orders.get_item(Key={"order_id": order_id}, ConsistentRead=True).get("Item"),
                        order_id, customer_id)
    if order.get("status") not in REFUNDABLE_STATUSES:
        raise ToolError("ORDER_NOT_REFUNDABLE", f"Order {order_id} has status {order.get('status')} and cannot be refunded.")

    amount_cents = amount * 100
    refunded_cents = int(order.get("refunded_cents", 0))
    remaining_cents = int(order["total_cents"]) - refunded_cents
    if amount_cents > remaining_cents:
        raise ToolError(
            "REFUND_EXCEEDS_ORDER_TOTAL",
            f"Refund of ${amount} exceeds the refundable amount ${cents_to_dollars(remaining_cents)} for order {order_id}.",
        )

    record = {
        "idempotency_key": key,
        "refund_id": f"RF-{uuid.uuid4().hex[:12].upper()}",
        "order_id": order_id,
        "customer_id": customer_id,
        "amount_cents": amount_cents,
        "reason": reason,
        "status": "APPROVED",
        "request_fingerprint": fingerprint,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    # table.meta.client is the resource's client: it converts plain Python values to
    # DynamoDB attribute values itself, so values are passed unserialized.
    try:
        refunds.meta.client.transact_write_items(TransactItems=[
            {"Put": {
                "TableName": refunds.name,
                "Item": record,
                "ConditionExpression": "attribute_not_exists(idempotency_key)",
            }},
            {"Update": {
                "TableName": orders.name,
                "Key": {"order_id": order_id},
                "UpdateExpression": "SET refunded_cents = :new",
                "ConditionExpression": "refunded_cents = :expected",
                "ExpressionAttributeValues": {
                    ":new": refunded_cents + amount_cents,
                    ":expected": refunded_cents,
                },
            }},
        ])
    except ClientError as e:
        if e.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        reasons = [r.get("Code") for r in e.response.get("CancellationReasons", [])]
        if reasons and reasons[0] == "ConditionalCheckFailed":
            # A concurrent request with the same key won the race: return its result.
            winner = _get_refund(refunds, key)
            if winner:
                return _replay(winner, fingerprint, key, customer_id)
        if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed":
            raise ToolError("CONCURRENT_UPDATE", f"Order {order_id} was updated at the same time. Please retry.",
                            retryable=True) from e
        raise ToolError("TRANSACTION_CONFLICT", "The refund could not be completed due to a conflict. Please retry.",
                        retryable=True) from e

    log_event(20, "refund created", idempotency_key=key, refund_id=record["refund_id"],
              order_id=order_id, amount=amount)
    return {"status": "ok", "idempotent_replay": False, "refund": _public_refund(record),
            "message": f"Refund of ${amount} for order {order_id} approved."}
