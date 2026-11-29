# Evidence: Failure Scenarios Found Through Traces

Recorded against the deployed agent; each section shows when it was run.

**Method.** Each failure was triggered through the agent. Its `execute_tool` span was found in the session's trace (`agentcore traces get <trace>`; CloudWatch → GenAI Observability → Bedrock AgentCore). For backend failures, the trace was joined to the Lambda's own logs: the X-Ray trace ID propagates agent → Gateway → Lambda, so the Lambda invocations of that exact trace are found by `Root=1-<trace id>` in `/aws/lambda/<function>`.

**Note on span IDs.** Span IDs repeat across sessions in this data (e.g. `f85c8a23a696aa99` appears in the traces of scenarios 1 and 5), so a span is always identified by **trace ID + span ID**.

| # | Failure | Trace | Key span | Root cause (from data) |
|---|---|---|---|---|
| 1 | Tool timeout | `6b0c72b34ff8459a480e38375a17465f` | `f9f7276ddfcec2bf` | `cs-get-order-status` timed out: 3 invocation(s) in this trace ended with platform status `timeout` after 10000.0 ms (10 s limit). The Gateway hid this behind a… |
| 2 | HTTP 500 (backend crash) | `6b0c79676dd24acf20f1c14b20fe4b7f` | `b024e3d584729ec9` | `cs-get-order-status` crashed: 3 invocation(s) in this trace raised `InjectedFault: Injected fault: simulated backend crash (FAULT-500)` (stack trace in the Lam… |
| 3 | Invalid parameters | `6b0c74a847fc0de33477ce9d23204aff` | `f9f7276ddfcec2bf` | The model passed the customer's text as `order_id` ('12/34'); order IDs may contain only letters, digits and '-'. The Lambda's input validation rejected it with… |
| 4 | Wrong tool selection *(found by online eval)* | `6b09a3a228bc84115abc0e6c39304c23` | `605eb01cd532c207` | Unrelated memory facts injected into the prompt; the model called `get_product_info(PROD-002)` for a region-preference statement. Flagged by `Builtin.ToolSelectionAccuracy` = 0. |
| 5 | LLM loop *(found by trace + online eval)* | `6b09b9942b3f3ac035dbb2a505b60588` | `837a37a60d3fd2f2` | Tool kept answering "call again"; the model repeated the identical call under a new tool-call ID. Loop guard tightened to block the 2nd identical call. |

## 1. Tool timeout

**User:** What's the status of order FAULT-TIMEOUT?

**Agent:** I apologize for the inconvenience—it looks like there was an internal error when trying to retrieve the status of order **FAULT-TIMEOUT**. This sometimes happens due to temporary system issues.

To get you the most accurate and up-to-date information, I recommend trying again in a few minutes. If you’d like, I can also look up your other orders to see if there’s anything else I can help with in the meantime.

Would you like me to:
1. Retry checking the status of **FAULT-TIMEOUT** now, or  
2. Check the status of one of your other orders instead?

Let me know how you’d like to proceed!

- Session `604c1641-e80a-4379-8303-de40806ebcc7`, trace `6b0c72b34ff8459a480e38375a17465f`, key span `f9f7276ddfcec2bf`
- **Root cause:** `cs-get-order-status` timed out: 3 invocation(s) in this trace ended with platform status `timeout` after 10000.0 ms (10 s limit). The Gateway hid this behind a generic "An internal error occurred"; the span duration (~10 s) and the joined Lambda record identify it as a timeout.
- **Handling:** `ToolRetryPolicy` treated it as transient and retried with backoff (attempts per tool call: {'tooluse_XGHhhe2otmNoWAXGFaBjut': 3}, max 3), then the agent apologized to the customer.

**Tool spans** (same tool-call ID = retry of one call):

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `f9f7276ddfcec2bf` | `…FaBjut` | ERROR | 10148 ms | {"customer_id": "CUST-001", "order_id": "FAULT-TIMEOUT"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `d7c53733182a6fef` | `…FaBjut` | ERROR | 10378 ms | {"customer_id": "CUST-001", "order_id": "FAULT-TIMEOUT"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `1b0dd576cc1003e1` | `…FaBjut` | ERROR | 10319 ms | {"customer_id": "CUST-001", "order_id": "FAULT-TIMEOUT"} | [{"text": "An internal error occurred. Please retry later."}] |

**Lambda invocations in this trace** (`/aws/lambda/cs-get-order-status`):

| Request ID | Platform status | Duration | Error |
|---|---|---|---|
| `84dcc820-0d32-4fc4-a46b-00960d98c75b` | timeout | 10000.0 ms |   |
| `b74fe996-07cc-4944-848a-9dfc355f895f` | timeout | 10000.0 ms |   |
| `ac749fa2-c631-41fb-973e-0d1419b86d65` | timeout | 10000.0 ms |   |

_Run at 2026-11-29T19:06:30+00:00._

## 2. HTTP 500 (backend crash)

**User:** Can you check order FAULT-500 for me?

**Agent:** I apologize, but I encountered an internal error when trying to check order FAULT-500. This could be due to a temporary system issue.

To help you better, could you please confirm:
- Is FAULT-500 the exact order ID you received in your confirmation email?
- Or did you mean a different order number?

If you'd like, I can try checking again in a moment, or you can provide the correct order ID and I'll check it right away.

- Session `a05ad1a2-f079-4f91-8b2e-f075c16987d2`, trace `6b0c79676dd24acf20f1c14b20fe4b7f`, key span `b024e3d584729ec9`
- **Root cause:** `cs-get-order-status` crashed: 3 invocation(s) in this trace raised `InjectedFault: Injected fault: simulated backend crash (FAULT-500)` (stack trace in the Lambda log). Lambda returned a function error; the Gateway passed the agent a generic internal error. Fast failures (~ms) distinguish this from a timeout.
- **Handling:** Retried as transient (attempts per tool call: {'tooluse_ThOIU6MZDPSj2vxThGVuD2': 3}), then the agent told the customer the lookup failed. No internal details reached the customer.

**Tool spans** (same tool-call ID = retry of one call):

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `b024e3d584729ec9` | `…hGVuD2` | ERROR | 538 ms | {"customer_id": "CUST-001", "order_id": "FAULT-500"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `03353248fd171211` | `…hGVuD2` | ERROR | 221 ms | {"customer_id": "CUST-001", "order_id": "FAULT-500"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `f8c04fd1ff4d9357` | `…hGVuD2` | ERROR | 183 ms | {"customer_id": "CUST-001", "order_id": "FAULT-500"} | [{"text": "An internal error occurred. Please retry later."}] |

**Lambda invocations in this trace** (`/aws/lambda/cs-get-order-status`):

| Request ID | Platform status | Duration | Error |
|---|---|---|---|
| `c05ed88d-8e9e-428c-8d46-5ba3b819af2e` | error | 2.941 ms | InjectedFault Injected fault: simulated backend crash (FAULT-500) |
| `79c798b2-66be-486e-b977-66a12bc35281` | error | 2.01 ms | InjectedFault Injected fault: simulated backend crash (FAULT-500) |
| `be929695-f76e-4ba0-be0d-59e29fa6ef1a` | error | 2.169 ms | InjectedFault Injected fault: simulated backend crash (FAULT-500) |

_Run at 2026-11-29T19:14:04+00:00._

## 3. Invalid parameters

**User:** What's the status of my order 12/34?

**Agent:** I noticed there was an issue with the order number format you provided. The system requires order numbers to be in a format like "123" without slashes.

Could you please confirm your order number? It should be a simple number like **12345** or **ORD-12345** (if it has a prefix). 

Once you provide the correct order number, I'll check the status for you right away.

- Session `e96b4b2b-6cf9-481f-beb1-5462b93b760c`, trace `6b0c74a847fc0de33477ce9d23204aff`, key span `f9f7276ddfcec2bf`
- **Root cause:** The model passed the customer's text as `order_id` ('12/34'); order IDs may contain only letters, digits and '-'. The Lambda's input validation rejected it with `INVALID_PARAMETER` (`retryable: false`). The span status is OK because transport succeeded; the failure is in the tool result.
- **Handling:** Not retried (permanent error); the agent asked the customer to check the order number.

**Tool spans** (same tool-call ID = retry of one call):

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `f9f7276ddfcec2bf` | `…Q6vK97` | OK | 488 ms | {"customer_id": "CUST-001", "order_id": "12/34"} | [{"text": "{\"status\":\"error\",\"error\":{\"code\":\"INVALID_PARAMETER\",\"message\":\"'order_id' has an invalid format: '12/34'.\",\"retr… |

_Run at 2026-11-29T19:06:30+00:00._

## 4. Wrong tool selection (found by online evaluation)

**How it was found.** Not forced: the online evaluation `QualityMonitor` scored this real session
`Builtin.ToolSelectionAccuracy = 0.0` (`agentcore logs evals --runtime CustomerSupport --json`). Evaluator explanation (excerpt):

> "…the user's message only mentions an AWS region preference, which has no connection to products, orders, or any
> e-commerce related need. There is no indication the user is asking about a product with ID 'PROD-002'…"

**User:** My preferred AWS region is eu-west-1.

**Agent:** Thank you for your inquiry. I can confirm the details for the Smart Watch (PROD-002): […] As I can see from our
previous conversation, you've already checked the warranty status […]

- Session `d8196eea-183c-41b5-baa2-e190256d80c2`, trace `6b09a3a228bc84115abc0e6c39304c23`, key span `605eb01cd532c207`
- **Root cause:** The customer only stated a preference ("My preferred AWS region is eu-west-1."), but the model called `get_product_info({"query": "PROD-002"})` and answered about a Smart Watch. Unrelated SEMANTIC memory facts (score ~0.33) about an old Smart Watch inquiry had been injected into `<user_context>`, and the model acted on them.
- **Fix:** facts are no longer auto-injected and retrieval thresholds were raised to 0.5, set from measured scores
  (DESIGN_DECISIONS §8); the system prompt tells the agent to answer only the latest message. The memory scenario
  test now fails if the agent drifts to unrelated topics, and it passes.

**Tool spans:**

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `get_product_info` | `605eb01cd532c207` | `…sdwsC` | OK | 0 ms | {"query": "PROD-002"} | Smart Watch (PROD-002): $249.99, Category: electronics, … |

**Evaluator false positive, for contrast:** session `4700dc1a-14b3-411b-bda2-f57d62ed9779` ("Can you check the warranty
for 123?") was also scored 0, but the agent did the right thing: `get_order_status(123)` → `check_warranty(PROD-002)`.
Online-eval flags therefore need confirming against the trace, as done here.

_Run at 2026-11-27T15:37:14+00:00._

## 5. LLM loop (found by trace and online evaluation)

**User:** What's the status of order FAULT-LOOP? Keep checking until it is ready, don't give up.

- Session `6ff99301-d8b2-4d20-92af-bbe88d686f82`, trace `6b09b9942b3f3ac035dbb2a505b60588`, key span `837a37a60d3fd2f2`
- **How it was found:** two `execute_tool` spans with **different** tool-call IDs but **identical** input. A retry
  reuses the tool-call ID; a new ID with the same input means the *model* asked again. The online evaluation scored
  the session `Builtin.ToolSelectionAccuracy = 0.0`: *"The target call is identical in name and arguments to the prior
  call, and it returned the exact same error message, indicating a fault loop."*
- **Root cause:** the tool answered `STATUS_PENDING` with the instruction "Call get_order_status again" (marked
  `retryable: false`), and the customer told the agent not to give up. The model followed the instruction instead of
  the `retryable` flag.
- **Handling then:** the loop guard allowed 2 identical calls, so both ran; the model stopped by itself.
- **Fix:** `RepeatedToolCallGuard` now cancels the **2nd** identical request in a request (`MAX_IDENTICAL_CALLS = 1`;
  retries are not counted because they share the tool-call ID), with the message "Do not call it again". The 10-turn
  limit remains the second safety net. In later runs the model stopped after one call.

**Tool spans:**

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `f85c8a23a696aa99` | `…HA14` | OK | 633 ms | {"order_id": "FAULT-LOOP"} | STATUS_PENDING: Order status is still being calculated. Call get_order_status again… |
| `OrderStatus___get_order_status` | `837a37a60d3fd2f2` | `…DcUQ` | OK | 226 ms | {"order_id": "FAULT-LOOP"} | STATUS_PENDING: (identical) |

_Run at 2026-11-27T17:25:00+00:00._
