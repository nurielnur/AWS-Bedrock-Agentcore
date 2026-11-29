"""Shared helpers: input validation, structured errors, logging and AWS clients.

Response contract (what the agent sees as the tool result):

    success: {"status": "ok", ...tool fields}
    failure: {"status": "error", "error": {"code": str, "message": str, "retryable": bool}}

Business errors are returned, not raised, so the agent gets a clear message it can
explain to the customer, and `retryable` tells the caller whether retrying can help.
"""

import functools
import json
import logging
import os
import re
import time
from decimal import Decimal
from typing import Any, Callable

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# Fail fast inside the Lambda timeout and let the SDK retry transient errors
# (throttling, 5xx) with exponential backoff.
AWS_CONFIG = Config(
    connect_timeout=2,
    read_timeout=3,
    retries={"mode": "standard", "max_attempts": 3},
)

RETRYABLE_AWS_CODES = {
    "ProvisionedThroughputExceededException",
    "ThrottlingException",
    "RequestLimitExceeded",
    "InternalServerError",
    "ServiceUnavailable",
    "TransactionConflictException",
}


class ToolError(Exception):
    """A failure the caller should see, with a stable code and a retry hint."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    def to_response(self) -> dict:
        return {"status": "error", "error": {"code": self.code, "message": self.message, "retryable": self.retryable}}


# --- AWS resources (created lazily so tests can patch the environment first) ------------

_resources: dict[str, Any] = {}


def dynamodb():
    if "dynamodb" not in _resources:
        _resources["dynamodb"] = boto3.resource("dynamodb", config=AWS_CONFIG)
    return _resources["dynamodb"]


def table(env_var: str):
    name = os.environ.get(env_var)
    if not name:
        raise ToolError("CONFIGURATION_ERROR", "The service is not configured correctly.", retryable=False)
    return dynamodb().Table(name)


def reset_clients() -> None:
    """Drop cached clients (used by tests)."""
    _resources.clear()


# --- Input validation ---------------------------------------------------------------

def require_str(event: dict, field: str, *, pattern: re.Pattern | None = None, max_len: int = 200,
                normalize: Callable[[str], str] = str.strip) -> str:
    value = event.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ToolError("INVALID_PARAMETER", f"'{field}' is required and must be a non-empty string.")
    value = normalize(value)
    if len(value) > max_len:
        raise ToolError("INVALID_PARAMETER", f"'{field}' must be at most {max_len} characters.")
    if pattern and not pattern.fullmatch(value):
        raise ToolError("INVALID_PARAMETER", f"'{field}' has an invalid format: {value!r}.")
    return value


CUSTOMER_ID = re.compile(r"CUST-\d{3,10}")


def require_customer_id(event: dict, field: str = "customer_id") -> str:
    """The signed-in customer's ID. The Gateway's Cedar policy only lets a call through when
    this matches the `customer_id` claim in the caller's token, so it identifies the caller."""
    return require_str(event, field, pattern=CUSTOMER_ID, max_len=15, normalize=lambda v: v.strip().upper())


def require_int(event: dict, field: str, *, minimum: int, maximum: int) -> int:
    value = event.get(field)
    # bool is a subclass of int; a float is accepted only if it is a whole number.
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ToolError("INVALID_PARAMETER", f"'{field}' is required and must be a whole number.")
    if value != int(value):
        raise ToolError("INVALID_PARAMETER", f"'{field}' must be a whole number.")
    value = int(value)
    if not minimum <= value <= maximum:
        raise ToolError("INVALID_PARAMETER", f"'{field}' must be between {minimum} and {maximum}.")
    return value


# --- Serialization ------------------------------------------------------------------

def to_plain(value: Any) -> Any:
    """Convert DynamoDB Decimals to int/float, recursively."""
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    if isinstance(value, dict):
        return {k: to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    return value


def cents_to_dollars(cents: Any) -> float:
    return round(int(cents) / 100, 2)


# --- Handler wrapper ----------------------------------------------------------------

def tool_name(context: Any) -> str:
    """Gateway passes the tool name as '<Target>___<tool>' in the client context."""
    try:
        return context.client_context.custom["bedrockAgentCoreToolName"]
    except (AttributeError, KeyError, TypeError):
        return "unknown"


def log_event(level: int, message: str, **fields: Any) -> None:
    logger.log(level, json.dumps({"message": message, **fields}, default=str))


def tool_handler(func: Callable[[dict, Any], dict]) -> Callable[[dict, Any], dict]:
    """Wrap a tool: validate the event, map every failure to a structured error, log the outcome."""

    @functools.wraps(func)
    def wrapper(event: Any, context: Any) -> dict:
        started = time.monotonic()
        name = tool_name(context)
        request_id = getattr(context, "aws_request_id", None)
        try:
            if not isinstance(event, dict):
                raise ToolError("INVALID_PARAMETER", "Tool input must be a JSON object.")
            result = func(event, context)
            outcome = {"status": "ok"}
        except ToolError as e:
            result = e.to_response()
            outcome = {"status": "error", "error_code": e.code, "retryable": e.retryable}
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "Unknown")
            retryable = code in RETRYABLE_AWS_CODES
            log_event(logging.ERROR, "AWS call failed", tool=name, request_id=request_id, aws_error=code)
            result = ToolError("DEPENDENCY_ERROR", "A backend service failed. Please try again later.",
                               retryable=retryable).to_response()
            outcome = {"status": "error", "error_code": "DEPENDENCY_ERROR", "retryable": retryable}
        except BotoCoreError as e:
            log_event(logging.ERROR, "AWS connection failed", tool=name, request_id=request_id,
                      aws_error=type(e).__name__)
            result = ToolError("DEPENDENCY_UNAVAILABLE", "A backend service is unavailable. Please try again later.",
                               retryable=True).to_response()
            outcome = {"status": "error", "error_code": "DEPENDENCY_UNAVAILABLE", "retryable": True}
        except Exception:  # noqa: BLE001 - last line of defense; details go to logs, not to the caller
            logger.exception("Unhandled error in tool %s (request %s)", name, request_id)
            result = ToolError("INTERNAL_ERROR", "An unexpected error occurred.", retryable=False).to_response()
            outcome = {"status": "error", "error_code": "INTERNAL_ERROR", "retryable": False}

        log_event(logging.INFO, "tool invocation", tool=name, request_id=request_id,
                  duration_ms=round((time.monotonic() - started) * 1000), **outcome)
        return result

    return wrapper
