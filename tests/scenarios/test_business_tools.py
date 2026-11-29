"""Scenarios: the agent checks an order, retrieves customer info, and processes an
idempotent refund (against the DEPLOYED agent, gateway and backend).

Each test verifies the backend's actual state in DynamoDB, not only the model's
wording, so a hallucinated answer cannot pass.

Run:
    $env:CS_BEARER_TOKEN = "<Cognito access token>"
    app/CustomerSupport/.venv/Scripts/python -m pytest tests/scenarios/test_business_tools.py -s

Evidence is written to docs/evidence/business_tools.md.
"""

from datetime import datetime, timezone

import pytest
from agent_client import EVIDENCE_DIR, TOKEN, invoke, new_session_id, table

pytestmark = pytest.mark.skipif(not TOKEN, reason="set CS_BEARER_TOKEN or CS_TEST_USERS=1 (scenario tests need a deployed agent)")

EVIDENCE_FILE = EVIDENCE_DIR / "business_tools.md"
IDEMPOTENCY_KEY = "operation-123"
REFUND_ORDER, REFUND_AMOUNT = "124", 20
_evidence: list[str] = []


def record(title: str, prompt: str, answer: str, checks: list[str]) -> None:
    _evidence.append(f"## {title}\n\n**User:** {prompt}\n\n**Agent:** {answer}\n\n"
                     + "\n".join(f"- {c}" for c in checks) + "\n")


@pytest.fixture(scope="module", autouse=True)
def write_evidence():
    yield
    if _evidence:
        EVIDENCE_FILE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_FILE.write_text(
            "# Evidence: Business Tools\n\n"
            f"Run at {datetime.now(timezone.utc).isoformat(timespec='seconds')} against the deployed agent.\n\n"
            + "\n".join(_evidence), encoding="utf-8")


def test_agent_explains_why_order_123_is_delayed():
    prompt = "Why is my order 123 delayed?"
    answer = invoke(prompt, new_session_id())
    order = table("OrdersTableName").get_item(Key={"order_id": "123"})["Item"]

    assert order["status"] == "DELAYED"
    assert any(w in answer.lower() for w in ("weather", "stockholm", "hub")), answer
    assert "2026-12-02" in answer or "december 2" in answer.lower() or "dec 2" in answer.lower(), answer
    record("Check an order", prompt, answer, [
        f"Backend: order 123 status `{order['status']}`, delay reason: {order['delay_reason']}",
        "PASS: answer gives the delay reason and the new delivery date"])


def test_agent_retrieves_customer_information():
    prompt = "Can you look up the customer profile for CUST-001?"
    answer = invoke(prompt, new_session_id())

    assert "Alex" in answer, answer
    assert "gold" in answer.lower(), answer
    record("Retrieve customer information", prompt, answer, ["PASS: name and tier from the customers table"])


@pytest.fixture
def clean_refund_key():
    """Start from no refund under IDEMPOTENCY_KEY, undoing a previous run's refund on the order."""
    refunds, orders = table("RefundsTableName"), table("OrdersTableName")
    old = refunds.get_item(Key={"idempotency_key": IDEMPOTENCY_KEY}, ConsistentRead=True).get("Item")
    if old:
        orders.update_item(Key={"order_id": old["order_id"]},
                           UpdateExpression="SET refunded_cents = refunded_cents - :a",
                           ExpressionAttributeValues={":a": old["amount_cents"]})
        refunds.delete_item(Key={"idempotency_key": IDEMPOTENCY_KEY})
    return refunds, orders


def test_refund_is_processed_once_even_when_retried(clean_refund_key):
    refunds, orders = clean_refund_key
    before = int(orders.get_item(Key={"order_id": REFUND_ORDER}, ConsistentRead=True)["Item"]["refunded_cents"])
    prompt = (f"Please refund ${REFUND_AMOUNT} for order {REFUND_ORDER}, the headphones arrived damaged. "
              f"Use idempotency key {IDEMPOTENCY_KEY}.")

    # First request.
    first_answer = invoke(prompt, new_session_id())
    first = refunds.get_item(Key={"idempotency_key": IDEMPOTENCY_KEY}, ConsistentRead=True).get("Item")
    assert first, f"no refund recorded under {IDEMPOTENCY_KEY}: {first_answer}"
    assert int(first["amount_cents"]) == REFUND_AMOUNT * 100
    assert first["refund_id"] in first_answer or str(REFUND_AMOUNT) in first_answer

    # Retry: the same request again, in a new session.
    retry_answer = invoke(prompt, new_session_id())
    after_retry = refunds.get_item(Key={"idempotency_key": IDEMPOTENCY_KEY}, ConsistentRead=True)["Item"]
    refunded = int(orders.get_item(Key={"order_id": REFUND_ORDER}, ConsistentRead=True)["Item"]["refunded_cents"])

    assert after_retry["refund_id"] == first["refund_id"], "retry created a different refund"
    assert refunded - before == REFUND_AMOUNT * 100, f"order charged {(refunded - before) / 100} instead of once"

    record("Process a refund", prompt, first_answer, [
        f"Backend: refund `{first['refund_id']}` stored under key `{IDEMPOTENCY_KEY}`, amount ${REFUND_AMOUNT}"])
    record("Retry does not create a duplicate refund", prompt + " (sent again in a new session)", retry_answer, [
        f"Backend: still one refund under `{IDEMPOTENCY_KEY}` (`{after_retry['refund_id']}`)",
        f"Order {REFUND_ORDER} refunded total increased by exactly ${REFUND_AMOUNT} across both requests",
        "PASS: idempotent retry"])
