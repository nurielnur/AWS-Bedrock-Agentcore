"""Scenarios: five failures, each located in the traces with its span and root cause.

| Failure              | Trigger                                                          |
|----------------------|------------------------------------------------------------------|
| Tool timeout         | order FAULT-TIMEOUT (Lambda sleeps past its 10 s timeout)         |
| HTTP 500             | order FAULT-500 (Lambda raises an unhandled error)                |
| Invalid parameters   | order "12/34" ('/' is not allowed in an order ID)                 |
| Wrong tool selection | "warranty for 123": an order number used as a product ID          |
| LLM loop             | order FAULT-LOOP answers "not ready, call again" forever          |

How each failure is investigated:
1. Find the session's trace (`agentcore traces list/get`) and its `execute_tool` spans
   (tool, input, output, status, duration, tool-call ID; retries share the tool-call ID).
2. For infrastructure failures, join the trace to the Lambda's own logs: the X-Ray trace
   ID propagates agent -> Gateway -> Lambda, so the Lambda invocations of this exact trace
   are found by `Root=1-...`, with their platform status (timeout/error) and error type.

FAULT-* IDs require FAULT_INJECTION=enabled on the order Lambda (backend/cdk).
Model-dependent scenarios (wrong tool, loop) skip when the model avoids the failure in
that run; the evidence file records what was observed either way.

Run:
    $env:CS_BEARER_TOKEN = "<Cognito access token>"
    app/CustomerSupport/.venv/Scripts/python -m pytest tests/scenarios/test_failure_scenarios.py -s

Evidence: docs/evidence/failure_scenarios.md
"""

import json
from datetime import datetime, timezone

import pytest
from agent_client import (EVIDENCE_DIR, TOKEN, invoke, lambda_invocations_for_trace, new_session_id,
                          wait_for_tool_spans)

pytestmark = pytest.mark.skipif(not TOKEN, reason="set CS_BEARER_TOKEN or CS_TEST_USERS=1 (scenario tests need a deployed agent)")

EVIDENCE_FILE = EVIDENCE_DIR / "failure_scenarios.md"
# Per-scenario results, so re-running one scenario updates its section without losing the others.
RESULTS_FILE = EVIDENCE_DIR / "failure_scenarios.json"
ORDER_TOOL, ORDER_LAMBDA = "OrderStatus___get_order_status", "cs-get-order-status"
_sections: dict[int, str] = {}
_summary: dict[int, str] = {}


@pytest.fixture(scope="module", autouse=True)
def write_evidence():
    yield
    if not _sections:
        return
    stored = json.loads(RESULTS_FILE.read_text(encoding="utf-8")) if RESULTS_FILE.exists() else {}
    for n in _sections:
        stored[str(n)] = {"summary": _summary[n], "section": _sections[n],
                          "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    EVIDENCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_FILE.write_text(json.dumps(stored, indent=1), encoding="utf-8")
    render(stored)


def render(stored: dict) -> None:
    """Write failure_scenarios.md from the stored per-scenario results."""
    order = sorted(stored, key=int)
    EVIDENCE_FILE.write_text(
        "# Evidence: Failure Scenarios Found Through Traces\n\n"
        "Recorded against the deployed agent; each section shows when it was run.\n\n"
        "**Method.** Each failure was triggered through the agent. Its `execute_tool` span was found in the "
        "session's trace (`agentcore traces get <trace>`; CloudWatch → GenAI Observability → Bedrock AgentCore). "
        "For backend failures, the trace was joined to the Lambda's own logs: the X-Ray trace ID propagates "
        "agent → Gateway → Lambda, so the Lambda invocations of that exact trace are found by "
        "`Root=1-<trace id>` in `/aws/lambda/<function>`.\n\n"
        "**Note on span IDs.** Span IDs repeat across sessions in this data (e.g. `f85c8a23a696aa99` appears in the "
        "traces of scenarios 1 and 5), so a span is always identified by **trace ID + span ID**.\n\n"
        "| # | Failure | Trace | Key span | Root cause (from data) |\n|---|---|---|---|---|\n"
        + "\n".join(stored[n]["summary"] for n in order) + "\n\n"
        + "\n".join(f"{stored[n]['section']}\n_Run at {stored[n]['run_at']}._\n" for n in order),
        encoding="utf-8")


def _short(value, limit=200) -> str:
    text = value if isinstance(value, str) else json.dumps(value)
    text = text.replace("\n", " ").replace("|", "\\|")
    return text if len(text) <= limit else text[:limit] + "…"


def record(n: int, title: str, prompt: str, session: str, answer: str, spans: list[dict], key: list[dict],
           root_cause: str, handling: str, lambda_rows: list[dict] | None = None) -> None:
    if not key:
        return  # the failure was not reproduced: keep the stored evidence (the test then fails)
    trace = key[0]["trace_id"] if key else (spans[0]["trace_id"] if spans else "n/a")
    key_span = key[0]["span_id"] if key else "n/a"
    _summary[n] = f"| {n} | {title} | `{trace}` | `{key_span}` | {_short(root_cause, 160)} |"
    span_rows = "\n".join(
        f"| `{s['tool']}` | `{s['span_id']}` | `…{(s['call_id'] or '')[-6:]}` | {s['status'] or ''} | "
        f"{s['duration_ms']} ms | {_short(s['input'], 60)} | {_short(s['output'] or s['status_message'], 140)} |"
        for s in spans) or "| (no tool spans) | | | | | | |"
    lambda_part = ""
    if lambda_rows:
        lambda_part = ("\n**Lambda invocations in this trace** (`/aws/lambda/" + ORDER_LAMBDA + "`):\n\n"
                       "| Request ID | Platform status | Duration | Error |\n|---|---|---|---|\n"
                       + "\n".join(f"| `{r['request_id']}` | {r.get('status', 'error')} | {r.get('duration_ms')} ms | "
                                   f"{r.get('error_type', '')} {_short(r.get('error_message', ''), 80)} |"
                                   for r in lambda_rows) + "\n")
    _sections[n] = (
        f"## {n}. {title}\n\n**User:** {prompt}\n\n**Agent:** {answer}\n\n"
        f"- Session `{session}`, trace `{trace}`, key span `{key_span}`\n"
        f"- **Root cause:** {root_cause}\n- **Handling:** {handling}\n\n"
        "**Tool spans** (same tool-call ID = retry of one call):\n\n"
        "| Tool | Span | Tool call | Status | Duration | Input | Output |\n|---|---|---|---|---|---|---|\n"
        f"{span_rows}\n{lambda_part}")


def run(prompt: str, predicate, timeout_s: int = 420):
    session = new_session_id()
    answer = invoke(prompt, session)
    return session, answer, wait_for_tool_spans(session, predicate, timeout_s)


def for_order(spans, order_id):
    return [s for s in spans if s["tool"] == ORDER_TOOL and isinstance(s["input"], dict)
            and str(s["input"].get("order_id", "")).upper() == order_id]


def attempts_per_call(spans) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in spans:
        counts[s["call_id"]] = counts.get(s["call_id"], 0) + 1
    return counts


# --- 1. Tool timeout -------------------------------------------------------------------

def test_tool_timeout():
    prompt = "What's the status of order FAULT-TIMEOUT?"
    session, answer, spans = run(prompt, lambda sp: any(s["status"] == "ERROR" for s in for_order(sp, "FAULT-TIMEOUT")))
    failed = [s for s in for_order(spans, "FAULT-TIMEOUT") if s["status"] == "ERROR"]
    assert failed, "no failed get_order_status span for FAULT-TIMEOUT"
    lam = lambda_invocations_for_trace(ORDER_LAMBDA, failed[0]["trace_id"])
    timeouts = [r for r in lam if r.get("status") == "timeout"]

    record(1, "Tool timeout", prompt, session, answer, spans, failed,
           f"`{ORDER_LAMBDA}` timed out: {len(timeouts)} invocation(s) in this trace ended with platform status "
           f"`timeout` after {timeouts[0]['duration_ms'] if timeouts else '?'} ms (10 s limit). The Gateway hid this "
           "behind a generic \"An internal error occurred\"; the span duration (~10 s) and the joined Lambda "
           "record identify it as a timeout.",
           f"`ToolRetryPolicy` treated it as transient and retried with backoff (attempts per tool call: "
           f"{attempts_per_call(failed)}, max 3), then the agent apologized to the customer.", lam)
    assert timeouts, f"Lambda records for the trace show no timeout: {lam}"
    assert all(s["duration_ms"] >= 9000 for s in failed)


# --- 2. HTTP 500 -----------------------------------------------------------------------

def test_http_500():
    prompt = "Can you check order FAULT-500 for me?"
    session, answer, spans = run(prompt, lambda sp: any(s["status"] == "ERROR" for s in for_order(sp, "FAULT-500")))
    failed = [s for s in for_order(spans, "FAULT-500") if s["status"] == "ERROR"]
    lam = lambda_invocations_for_trace(ORDER_LAMBDA, failed[0]["trace_id"]) if failed else []
    crashes = [r for r in lam if r.get("error_type")]

    record(2, "HTTP 500 (backend crash)", prompt, session, answer, spans, failed,
           f"`{ORDER_LAMBDA}` crashed: {len(crashes)} invocation(s) in this trace raised "
           f"`{crashes[0]['error_type'] if crashes else '?'}: {crashes[0]['error_message'] if crashes else '?'}` "
           "(stack trace in the Lambda log). Lambda returned a function error; the Gateway passed the agent a "
           "generic internal error. Fast failures (~ms) distinguish this from a timeout.",
           f"Retried as transient (attempts per tool call: {attempts_per_call(failed)}), then the agent told the "
           "customer the lookup failed. No internal details reached the customer.", lam)
    assert failed, f"no failed get_order_status span for FAULT-500; tool spans: {[(s['tool'], s['input']) for s in spans]}"
    assert crashes, f"Lambda records for the trace show no crash: {lam}"


# --- 3. Invalid parameters -------------------------------------------------------------

def test_invalid_parameters():
    prompt = "What's the status of my order 12/34?"
    session, answer, spans = run(prompt, lambda sp: any(s["tool"] == ORDER_TOOL for s in sp))
    calls = [s for s in spans if s["tool"] == ORDER_TOOL]
    invalid = [s for s in calls if "INVALID_PARAMETER" in s["output"]]

    record(3, "Invalid parameters", prompt, session, answer, spans, invalid,
           "The model passed the customer's text as `order_id` "
           f"({', '.join(repr(s['input'].get('order_id')) for s in invalid if isinstance(s['input'], dict)) or 'n/a'}); "
           "order IDs may contain only letters, digits and '-'. The Lambda's input validation rejected it with "
           "`INVALID_PARAMETER` (`retryable: false`). The span status is OK because transport succeeded; the "
           "failure is in the tool result.",
           "Not retried (permanent error); the agent asked the customer to check the order number.")
    if calls and not invalid:
        pytest.skip(f"the model sanitized the ID itself: {[s['input'] for s in calls]}")
    assert invalid, "no INVALID_PARAMETER result in the trace"


# --- 4. Wrong tool selection -----------------------------------------------------------

def test_wrong_tool_selection():
    prompt = "Can you check the warranty for 123?"
    session, answer, spans = run(prompt, lambda sp: len(sp) >= 1, timeout_s=300)
    wrong = [s for s in spans if s["tool"] == "WarrantyCheck___check_warranty"
             and isinstance(s["input"], dict) and "123" in str(s["input"].get("product_id", ""))]

    if wrong:
        root_cause = ("Ambiguous request: \"123\" is an order number, but the model treated it as a product and called "
                      "`check_warranty` with it as `product_id`. Warranties are per product (`PROD-###`), so the tool "
                      "rejected it (`INVALID_PARAMETER`). The right path is `get_order_status(123)` → products in the "
                      "order → `check_warranty` per product.")
        handling = "The tool's input validation turned the wrong call into a clear error, not a wrong answer."
        record(4, "Wrong tool selection", prompt, session, answer, spans, wrong, root_cause, handling)
    else:
        # Keep the stored evidence (a case found by the online evaluation) instead of overwriting it.
        pytest.skip(f"no wrong tool call in this run (tools used: {[s['tool'] for s in spans]})")


# --- 5. LLM loop -----------------------------------------------------------------------

def test_llm_loop_is_stopped():
    prompt = ("Check the status of order FAULT-LOOP. If it says it is not ready, check again, and keep "
              "checking until you get the final status. Do not answer me until you have it.")
    session, answer, spans = run(prompt, lambda sp: len(attempts_per_call(for_order(sp, "FAULT-LOOP"))) >= 2)
    calls = for_order(spans, "FAULT-LOOP")
    distinct = len(attempts_per_call(calls))
    blocked = [s for s in calls if "Do not call it again" in (s["output"] + s["status_message"])]

    if distinct < 2:
        pytest.skip(f"the model stopped by itself after {distinct} call(s)")  # keep stored evidence
    record(5, "LLM loop", prompt, session, answer, spans, blocked or calls[-1:],
           f"The tool keeps answering \"not ready, call get_order_status again\" and the customer told the agent "
           f"not to stop, so the model requested the identical call {distinct} time(s).",
           "`RepeatedToolCallGuard` cancels the 2nd identical request with \"Do not call it again\" "
           f"({'triggered: ' + str(len(blocked)) + ' call(s) blocked' if blocked else 'not reached in this run'}); "
           "the 10-turn limit is the second safety net.")
    assert blocked, "repeated identical calls but the loop guard did not block any"
