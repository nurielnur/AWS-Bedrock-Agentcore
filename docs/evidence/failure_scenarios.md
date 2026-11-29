# Evidence: Failure Scenarios Found Through Traces

Recorded against the deployed agent; each section shows when it was run.

**Method.** Each failure was triggered through the agent. Its `execute_tool` span was found in the session's trace (`agentcore traces get <trace>`; CloudWatch → GenAI Observability → Bedrock AgentCore). For backend failures, the trace was joined to the Lambda's own logs: the X-Ray trace ID propagates agent → Gateway → Lambda, so the Lambda invocations of that exact trace are found by `Root=1-<trace id>` in `/aws/lambda/<function>`.

**Note on span IDs.** Span IDs repeat across sessions in this data (e.g. `f85c8a23a696aa99` appears in the traces of scenarios 1 and 5), so a span is always identified by **trace ID + span ID**.

| # | Failure | Trace | Key span | Root cause (from data) |
|---|---|---|---|---|
| 1 | Tool timeout | `6b09bbc34a11bfa1456cfcc568d0f5de` | `f85c8a23a696aa99` | `cs-get-order-status` timed out: 3 invocation(s) in this trace ended with platform status `timeout` after 10000.0 ms (10 s limit). The Gateway hid this behind a… |
| 2 | HTTP 500 (backend crash) | `6b09c3ea1fbb5c9b02b5dcb84963c812` | `e012526cc9311718` | `cs-get-order-status` crashed: 3 invocation(s) in this trace raised `InjectedFault: Injected fault: simulated backend crash (FAULT-500)` (stack trace in the Lam… |
| 3 | Invalid parameters | `6b09bdbe6b9cd934369c78b43589d2fd` | `35227b69f85c8a23` | The model passed the customer's text as `order_id` ('12/34'); order IDs may contain only letters, digits and '-'. The Lambda's input validation rejected it with… |
| 4 | Wrong tool selection *(found by online eval)* | `6b09a3a228bc84115abc0e6c39304c23` | `605eb01cd532c207` | Unrelated memory facts injected into the prompt; the model called `get_product_info(PROD-002)` for a region-preference statement. Flagged by `Builtin.ToolSelectionAccuracy` = 0. |
| 5 | LLM loop *(found by trace + online eval)* | `6b09b9942b3f3ac035dbb2a505b60588` | `837a37a60d3fd2f2` | Tool kept answering "call again"; the model repeated the identical call under a new tool-call ID. Loop guard tightened to block the 2nd identical call. |

## 1. Tool timeout

**User:** What's the status of order FAULT-TIMEOUT?

**Agent:** I apologize, but I'm still encountering a technical issue when trying to retrieve the status of order **FAULT-TIMEOUT**. The system is returning an internal error message.

This appears to be a temporary server-side issue. I recommend:

1. **Trying again in 5-10 minutes** - Sometimes these glitches resolve themselves quickly
2. **Checking your email** - If this order was recently placed, you might have a confirmation email with tracking information
3. **Contacting our support team directly** by phone if you need immediate assistance

In the meantime, I can help you with:
- Checking status of any other orders
- Looking up product information
- Reviewing return policies
- Or any other questions you might have

Would you like to try one of these options?

- Session `9585f19d-9a1f-426c-84a1-107ec42eb731`, trace `6b09bbc34a11bfa1456cfcc568d0f5de`, key span `f85c8a23a696aa99`
- **Root cause:** `cs-get-order-status` timed out: 3 invocation(s) in this trace ended with platform status `timeout` after 10000.0 ms (10 s limit). The Gateway hid this behind a generic "An internal error occurred"; the span duration (~10 s) and the joined Lambda record identify it as a timeout.
- **Handling:** `ToolRetryPolicy` treated it as transient and retried with backoff (attempts per tool call: {'tooluse_harSZnpt7OFyDFmcPrbyWK': 3}, max 3), then the agent apologized to the customer.

**Tool spans** (same tool-call ID = retry of one call):

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `f85c8a23a696aa99` | `…PrbyWK` | ERROR | 10537 ms | {"order_id": "FAULT-TIMEOUT"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `2d9518939388a03a` | `…PrbyWK` | ERROR | 10356 ms | {"order_id": "FAULT-TIMEOUT"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `2bc73273a1bca7f7` | `…PrbyWK` | ERROR | 10433 ms | {"order_id": "FAULT-TIMEOUT"} | [{"text": "An internal error occurred. Please retry later."}] |

**Lambda invocations in this trace** (`/aws/lambda/cs-get-order-status`):

| Request ID | Platform status | Duration | Error |
|---|---|---|---|
| `a0a5e72e-b7d7-4793-b13d-e5f4461bee9f` | timeout | 10000.0 ms |   |
| `9478f2f9-da55-41a0-aa65-ebff60c77af2` | timeout | 10000.0 ms |   |
| `773fd1e1-10f0-414c-a593-871b98a18c96` | timeout | 10000.0 ms |   |

_Run at 2026-11-27T17:31:10+00:00._

## 2. HTTP 500 (backend crash)

**User:** Can you check order FAULT-500 for me?

**Agent:** I apologize, but I encountered an internal error when trying to check order FAULT-500. This sometimes happens due to temporary system issues.

To get you the information you need as quickly as possible, could you please confirm:
- Is FAULT-500 the exact order ID shown in your order confirmation email?
- Or is it possible you have the order number with a different format (like ORD-FAULT-500 or #FAULT-500)?

If you have the exact order ID, I can try checking it again. Alternatively, if you have any other order details (like your customer ID or approximate order date), I can help look it up another way.

- Session `0a8ac625-de32-4720-8f9f-846acae2e72d`, trace `6b09c3ea1fbb5c9b02b5dcb84963c812`, key span `e012526cc9311718`
- **Root cause:** `cs-get-order-status` crashed: 3 invocation(s) in this trace raised `InjectedFault: Injected fault: simulated backend crash (FAULT-500)` (stack trace in the Lambda log). Lambda returned a function error; the Gateway passed the agent a generic internal error. Fast failures (~ms) distinguish this from a timeout.
- **Handling:** Retried as transient (attempts per tool call: {'tooluse_JF9jGBjcioZkANQSGmccAe': 3}), then the agent told the customer the lookup failed. No internal details reached the customer.

**Tool spans** (same tool-call ID = retry of one call):

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `e012526cc9311718` | `…GmccAe` | ERROR | 535 ms | {"order_id": "FAULT-500"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `dc72a4ff64489b56` | `…GmccAe` | ERROR | 190 ms | {"order_id": "FAULT-500"} | [{"text": "An internal error occurred. Please retry later."}] |
| `OrderStatus___get_order_status` | `32887173e4c4cc42` | `…GmccAe` | ERROR | 180 ms | {"order_id": "FAULT-500"} | [{"text": "An internal error occurred. Please retry later."}] |

**Lambda invocations in this trace** (`/aws/lambda/cs-get-order-status`):

| Request ID | Platform status | Duration | Error |
|---|---|---|---|
| `3f6b8614-c8ca-429e-aa5a-1d8acd3ec152` | error | 15.719 ms | InjectedFault Injected fault: simulated backend crash (FAULT-500) |
| `34547946-7eb2-4e94-a7a4-5909d73326b5` | error | 2.109 ms | InjectedFault Injected fault: simulated backend crash (FAULT-500) |
| `3a4003e0-bde9-4bd9-87d2-33d4879dc63d` | error | 2.088 ms | InjectedFault Injected fault: simulated backend crash (FAULT-500) |

_Run at 2026-11-27T18:08:05+00:00._

## 3. Invalid parameters

**User:** What's the status of my order 12/34?

**Agent:** I noticed there's an issue with the order number format you provided (12/34). Our system requires order numbers to be in a format like "ORD-123" or just the numbers without special characters.

Could you please provide your order number again using one of these formats:
- Just the numbers (e.g., 1234)
- With the "ORD-" prefix (e.g., ORD-1234)

This will help me look up your order status accurately.

- Session `8d4ec4cd-6544-4bcc-a745-943c0fb96f1c`, trace `6b09bdbe6b9cd934369c78b43589d2fd`, key span `35227b69f85c8a23`
- **Root cause:** The model passed the customer's text as `order_id` ('12/34'); order IDs may contain only letters, digits and '-'. The Lambda's input validation rejected it with `INVALID_PARAMETER` (`retryable: false`). The span status is OK because transport succeeded; the failure is in the tool result.
- **Handling:** Not retried (permanent error); the agent asked the customer to check the order number.

**Tool spans** (same tool-call ID = retry of one call):

| Tool | Span | Tool call | Status | Duration | Input | Output |
|---|---|---|---|---|---|---|
| `OrderStatus___get_order_status` | `35227b69f85c8a23` | `…VtkMEH` | OK | 460 ms | {"order_id": "12/34"} | [{"text": "{\"status\":\"error\",\"error\":{\"code\":\"INVALID_PARAMETER\",\"message\":\"'order_id' has an invalid format: '12/34'.\",\"retr… |

_Run at 2026-11-27T17:31:10+00:00._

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
