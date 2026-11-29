"""Agent-side reliability: retry classification, backoff, retry decisions and the loop guard."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app" / "CustomerSupport"))
from reliability.hooks import RepeatedToolCallGuard, ToolRetryPolicy, classify_failure  # noqa: E402


def result(text: str, status: str = "success") -> dict:
    return {"toolUseId": "t1", "status": status, "content": [{"text": text}]}


def tool_error(code: str, retryable: bool) -> dict:
    return result(json.dumps({"status": "error", "error": {"code": code, "message": "x", "retryable": retryable}}))


# --- classify_failure ------------------------------------------------------------------

@pytest.mark.parametrize("res,exc,expected", [
    (result('{"status": "ok", "order": {}}'), None, False),
    (tool_error("DEPENDENCY_UNAVAILABLE", True), None, True),
    (tool_error("CONCURRENT_UPDATE", True), None, True),
    (tool_error("ORDER_NOT_FOUND", False), None, False),
    (tool_error("INVALID_PARAMETER", False), None, False),
    # Gateway policy denial: never retry, even though it is an error.
    (result("Error: Tool Execution Denied: Tool call not allowed due to policy enforcement", "error"),
     Exception("Tool Execution Denied: Tool call not allowed due to policy enforcement"), False),
    (result("Error: timed out", "error"), TimeoutError("timed out"), True),
    (result("Error: x", "error"), ConnectionError("reset by peer"), True),
    (result("Error: HTTP 503 Service Unavailable", "error"), None, True),
    (result("Error: Rate exceeded", "error"), None, True),
    (result("Error: Internal Server Error", "error"), None, True),
    (result("Error: something odd", "error"), None, False),
])
def test_classify_failure(res, exc, expected):
    assert classify_failure(res, exc)[0] is expected


# --- backoff ---------------------------------------------------------------------------

def test_backoff_grows_exponentially_with_jitter_and_is_capped():
    policy = ToolRetryPolicy(base_delay=0.5, max_delay=4.0)
    for attempt, ceiling in [(1, 0.5), (2, 1.0), (3, 2.0), (4, 4.0), (8, 4.0)]:
        delays = [policy.backoff(attempt) for _ in range(200)]
        assert all(ceiling / 2 <= d <= ceiling for d in delays)
        assert max(delays) - min(delays) > 0  # jitter


# --- ToolRetryPolicy -------------------------------------------------------------------

def after_event(res, exc=None, name="OrderStatus___get_order_status", tool_input=None, tool_id="t1"):
    return SimpleNamespace(tool_use={"name": name, "toolUseId": tool_id, "input": tool_input or {"order_id": "123"}},
                           result=res, exception=exc, retry=False)


def run_policy(policy, event):
    asyncio.run(policy._maybe_retry(event))
    return event.retry


@pytest.fixture
def policy():
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    p = ToolRetryPolicy(max_attempts=3, sleep=fake_sleep)
    p.sleeps = sleeps
    return p


def test_transient_failure_is_retried_until_max_attempts(policy):
    decisions = [run_policy(policy, after_event(result("Error: timed out", "error"), TimeoutError()))
                 for _ in range(3)]
    assert decisions == [True, True, False]  # 3 attempts in total
    assert len(policy.sleeps) == 2
    assert policy.sleeps[1] >= policy.sleeps[0] / 2


def test_success_is_not_retried(policy):
    assert run_policy(policy, after_event(result('{"status": "ok"}'))) is False
    assert policy.sleeps == []


def test_policy_denial_is_never_retried(policy):
    denied = Exception("Tool Execution Denied: Tool call not allowed due to policy enforcement")
    event = after_event(result(f"Error: {denied}", "error"), denied, name="RefundCustomer___refund_customer",
                        tool_input={"order_id": "126", "amount": 5000, "idempotency_key": "k"})
    assert run_policy(policy, event) is False


def test_refund_is_retried_only_with_an_idempotency_key(policy):
    flaky = tool_error("DEPENDENCY_UNAVAILABLE", True)
    with_key = after_event(flaky, name="RefundCustomer___refund_customer",
                           tool_input={"order_id": "124", "amount": 5, "idempotency_key": "operation-123"})
    without_key = after_event(flaky, name="RefundCustomer___refund_customer", tool_id="t2",
                              tool_input={"order_id": "124", "amount": 5})
    assert run_policy(policy, with_key) is True
    assert run_policy(policy, without_key) is False


def test_attempts_are_counted_per_tool_call(policy):
    assert run_policy(policy, after_event(tool_error("X", True), tool_id="a")) is True
    assert run_policy(policy, after_event(tool_error("X", True), tool_id="b")) is True


# --- RepeatedToolCallGuard -------------------------------------------------------------

def before_event(tool_id, tool_input=None, name="OrderStatus___get_order_status"):
    return SimpleNamespace(tool_use={"name": name, "toolUseId": tool_id, "input": tool_input or {"order_id": "123"}},
                           cancel_tool=False)


def test_identical_calls_beyond_the_limit_are_cancelled():
    guard = RepeatedToolCallGuard(max_identical_calls=2)
    events = [before_event(f"t{i}") for i in range(4)]
    for e in events:
        guard._check(e)
    assert [bool(e.cancel_tool) for e in events] == [False, False, True, True]
    assert "Do not call it again" in events[2].cancel_tool


def test_retries_of_the_same_call_are_not_counted_as_a_loop():
    guard = RepeatedToolCallGuard(max_identical_calls=2)
    events = [before_event("same-id") for _ in range(5)]  # retries reuse the toolUseId
    for e in events:
        guard._check(e)
    assert not any(e.cancel_tool for e in events)


def test_different_inputs_are_not_a_loop():
    guard = RepeatedToolCallGuard(max_identical_calls=2)
    events = [before_event(f"t{i}", {"order_id": str(100 + i)}) for i in range(5)]
    for e in events:
        guard._check(e)
    assert not any(e.cancel_tool for e in events)


def test_guard_resets_for_each_request():
    guard = RepeatedToolCallGuard(max_identical_calls=1)
    guard._check(before_event("t1"))
    guard._reset(None)
    second = before_event("t2")
    guard._check(second)
    assert not second.cancel_tool


def test_default_guard_blocks_the_second_identical_request():
    guard = RepeatedToolCallGuard()
    first, second = before_event("t1"), before_event("t2")
    guard._check(first)
    guard._check(second)
    assert not first.cancel_tool and second.cancel_tool
