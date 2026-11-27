"""Controlled fault injection for the observability investigation (PLAN 6).

Only active when the Lambda has FAULT_INJECTION=enabled, and only for the reserved
order IDs below, so normal traffic is never affected. Disable it in production by
removing the environment variable.

| order_id        | Failure                                                         |
|-----------------|-----------------------------------------------------------------|
| FAULT-TIMEOUT   | Sleeps past the Lambda timeout -> "Task timed out"               |
| FAULT-500       | Unhandled exception -> Lambda function error (HTTP 500 upstream) |
| FAULT-LOOP      | Always answers "not ready, call again" -> tempts the model to loop |

The decorator sits OUTSIDE the tool's error-handling wrapper on purpose: timeouts and
crashes must be real infrastructure failures, not tidy structured errors.
"""

import functools
import json
import logging
import os
import time
from typing import Any, Callable

logger = logging.getLogger()

TIMEOUT_SLEEP_S = 15  # longer than the 10 s Lambda timeout


class InjectedFault(RuntimeError):
    """Raised for FAULT-500."""


def enabled() -> bool:
    return os.environ.get("FAULT_INJECTION") == "enabled"


def inject_faults(func: Callable[[dict, Any], dict]) -> Callable[[dict, Any], dict]:
    @functools.wraps(func)
    def wrapper(event: Any, context: Any) -> dict:
        order_id = str(event.get("order_id", "")).strip().upper() if isinstance(event, dict) else ""
        if not enabled() or not order_id.startswith("FAULT-"):
            return func(event, context)

        logger.warning(json.dumps({"message": "fault injected", "fault": order_id,
                                   "request_id": getattr(context, "aws_request_id", None)}))
        if order_id == "FAULT-TIMEOUT":
            time.sleep(TIMEOUT_SLEEP_S)
            return {"status": "ok", "order": {"order_id": order_id}}  # never reached in Lambda
        if order_id == "FAULT-500":
            raise InjectedFault("Injected fault: simulated backend crash (FAULT-500)")
        if order_id == "FAULT-LOOP":
            return {"status": "error", "error": {
                "code": "STATUS_PENDING",
                "message": "Order status is still being calculated. Call get_order_status again for this order.",
                "retryable": False}}
        return func(event, context)

    return wrapper
