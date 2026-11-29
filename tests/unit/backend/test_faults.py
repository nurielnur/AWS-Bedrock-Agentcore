"""Fault injection: active only when enabled and only for reserved FAULT-* order IDs."""

import pytest
from conftest import lambda_context

OWNER = "CUST-001"  # owns orders 123, 124, 126 and 127 in the seed data

from support_tools import faults, orders


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("FAULT_INJECTION", "enabled")
    monkeypatch.setattr(faults, "TIMEOUT_SLEEP_S", 0)


def test_disabled_by_default_fault_ids_are_normal_input(ddb, monkeypatch):
    monkeypatch.delenv("FAULT_INJECTION", raising=False)
    result = orders.handler({"order_id": "FAULT-500", "customer_id": OWNER}, lambda_context())
    assert result["error"]["code"] == "ORDER_NOT_FOUND"


def test_real_orders_are_unaffected_when_enabled(ddb, enabled):
    assert orders.handler({"order_id": "123", "customer_id": OWNER}, lambda_context())["status"] == "ok"


def test_fault_500_raises_a_real_unhandled_error(ddb, enabled):
    with pytest.raises(faults.InjectedFault):
        orders.handler({"order_id": "FAULT-500", "customer_id": OWNER}, lambda_context())


def test_fault_timeout_sleeps(ddb, enabled, monkeypatch):
    slept = []
    monkeypatch.setattr(faults.time, "sleep", slept.append)
    orders.handler({"order_id": "fault-timeout", "customer_id": OWNER}, lambda_context())
    assert slept == [0]


def test_fault_loop_asks_to_call_again(ddb, enabled):
    result = orders.handler({"order_id": "FAULT-LOOP", "customer_id": OWNER}, lambda_context())
    assert result["error"]["code"] == "STATUS_PENDING"
    assert "again" in result["error"]["message"]
