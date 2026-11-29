"""Strands hooks for reliable tool use.

ToolRetryPolicy
    Retries a failed tool call with exponential backoff and jitter, but only when the
    failure is transient (timeout, throttling, 5xx, or a tool error marked
    `retryable: true`). Authorization denials and invalid input are never retried.
    Refunds are only retried when the call carries an idempotency_key, so a retry can
    never create a second refund (the backend returns the original instead).

RepeatedToolCallGuard
    Stops an LLM loop: if the model requests the same tool with the same input more
    than MAX_IDENTICAL_CALLS time(s) in one request, further calls are cancelled with a
    message telling the model to stop repeating itself.

MAX_TURNS
    Hard cap on model turns per request, passed to Agent.stream_async(limits=...).
"""

import asyncio
import json
import logging
import random
from collections import defaultdict
from typing import Any

from strands.hooks import AfterToolCallEvent, BeforeInvocationEvent, BeforeToolCallEvent, HookProvider, HookRegistry

logger = logging.getLogger(__name__)

MAX_TURNS = 10
# The model never needs the exact same call (same tool, same input) twice in one request:
# transient failures are retried by ToolRetryPolicy under the same toolUseId, which this
# guard does not count. So the 2nd identical request is already a loop.
MAX_IDENTICAL_CALLS = 1

# Never retry these: retrying cannot change the outcome.
_PERMANENT_MARKERS = ("tool execution denied", "policy enforcement", "not allowed", "unauthorized",
                      "forbidden", "invalid", "validation")
# Transient infrastructure failures worth retrying.
_TRANSIENT_MARKERS = ("timed out", "timeout", "throttl", "rate exceeded", "too many requests",
                      "service unavailable", "temporarily", "internal server error", "internal error",
                      "bad gateway", "gateway timeout", " 500", " 502", " 503", " 504", "connection")


def _result_text(result: Any) -> str:
    try:
        return "".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
    except AttributeError:
        return ""


def classify_failure(result: Any, exception: BaseException | None) -> tuple[bool, str]:
    """Return (retryable, reason) for a tool outcome. A successful outcome is not retryable."""
    text = _result_text(result)

    # 1. Structured error from our backend: trust its `retryable` flag.
    try:
        body = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        body = None
    if isinstance(body, dict) and body.get("status") == "error" and isinstance(body.get("error"), dict):
        error = body["error"]
        return bool(error.get("retryable")), f"tool error {error.get('code')}"

    failed = exception is not None or (isinstance(result, dict) and result.get("status") == "error")
    if not failed:
        return False, "success"

    message = f"{type(exception).__name__}: {exception}" if exception else text
    lowered = message.lower()

    # 2. Authorization and validation failures are permanent.
    if any(m in lowered for m in _PERMANENT_MARKERS):
        return False, f"permanent: {message[:120]}"
    # 3. Timeouts, throttling, 5xx and connection errors are transient.
    if isinstance(exception, (TimeoutError, asyncio.TimeoutError, ConnectionError)) or \
            any(m in lowered for m in _TRANSIENT_MARKERS):
        return True, f"transient: {message[:120]}"
    return False, f"unclassified: {message[:120]}"


class ToolRetryPolicy(HookProvider):
    def __init__(self, max_attempts: int = 3, base_delay: float = 0.5, max_delay: float = 4.0,
                 sleep=asyncio.sleep):
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._sleep = sleep
        self._attempts: dict[str, int] = defaultdict(int)

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeInvocationEvent, self._reset)
        registry.add_callback(AfterToolCallEvent, self._maybe_retry)

    def _reset(self, event: BeforeInvocationEvent) -> None:
        self._attempts.clear()

    def backoff(self, attempt: int) -> float:
        """Exponential backoff with 'equal jitter': half fixed, half random."""
        ceiling = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return ceiling / 2 + random.uniform(0, ceiling / 2)

    async def _maybe_retry(self, event: AfterToolCallEvent) -> None:
        tool_use = event.tool_use
        tool_name, tool_id = tool_use.get("name", ""), tool_use.get("toolUseId", "")
        retryable, reason = classify_failure(event.result, event.exception)
        if not retryable:
            if reason != "success":
                logger.info(json.dumps({"message": "tool failed, not retrying", "tool": tool_name, "reason": reason}))
            return

        if tool_name.endswith("refund_customer") and not (tool_use.get("input") or {}).get("idempotency_key"):
            logger.warning(json.dumps({"message": "refund not retried: no idempotency_key", "tool": tool_name}))
            return

        self._attempts[tool_id] += 1
        attempt = self._attempts[tool_id]
        if attempt >= self.max_attempts:
            logger.warning(json.dumps({"message": "tool retries exhausted", "tool": tool_name,
                                       "attempts": attempt, "reason": reason}))
            return

        delay = self.backoff(attempt)
        logger.warning(json.dumps({"message": "retrying tool call", "tool": tool_name, "attempt": attempt + 1,
                                   "max_attempts": self.max_attempts, "delay_s": round(delay, 2),
                                   "reason": reason}))
        await self._sleep(delay)
        event.retry = True


class RepeatedToolCallGuard(HookProvider):
    def __init__(self, max_identical_calls: int = MAX_IDENTICAL_CALLS):
        self.max_identical_calls = max_identical_calls
        self._calls: dict[str, set[str]] = defaultdict(set)

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeInvocationEvent, self._reset)
        registry.add_callback(BeforeToolCallEvent, self._check)

    def _reset(self, event: BeforeInvocationEvent) -> None:
        self._calls.clear()

    def _check(self, event: BeforeToolCallEvent) -> None:
        tool_use = event.tool_use
        key = f"{tool_use.get('name')}:{json.dumps(tool_use.get('input'), sort_keys=True, default=str)}"
        # Count distinct model requests (toolUseIds); a retry reuses the same id.
        self._calls[key].add(str(tool_use.get("toolUseId")))
        count = len(self._calls[key])
        if count > self.max_identical_calls:
            logger.warning(json.dumps({"message": "repeated tool call blocked", "tool": tool_use.get("name"),
                                       "identical_calls": count}))
            event.cancel_tool = (
                f"This exact {tool_use.get('name')} call was already made {count - 1} times in this request. "
                "Do not call it again. Use the earlier result, or tell the customer what went wrong.")
