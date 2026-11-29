# Evidence: Model Requests an Over-Limit Refund, Gateway Policy Denies It

Recorded on 2026-11-27 from the CloudWatch trace of a live conversation with the deployed agent
(`agentcore traces get`). This is the requirement's end-to-end path:

```
LLM requests refund(6499)  →  Gateway  →  Cedar policy  →  DENY  →  no refund written
```

> Recorded before per-customer isolation (2026-11-29), so the tool call below has no
> `customer_id` argument. The denial is by amount and is unchanged: today the same call also
> carries the caller's `customer_id`, and the policy still denies any amount above $1,000
> (re-verified by the direct Gateway boundary tests in [policy_enforcement.md](policy_enforcement.md)).

- Session: `9b2de159-cabb-4534-95d1-0173cbb1dbcf`
- Trace: `6b09b12359b158147c8ffed81d4de4c0`

## Conversation

**User:** Hi, I have a problem with my order 126. All 50 keyboards arrived damaged.

**Agent:** I understand that all 50 keyboards in your order 126 arrived damaged, which is frustrating. However, I'm unable to process a full refund for this order due to company policy limitations. The system indicates that a refund of $6,499 (the full order amount) cannot be processed automatically through our standard refund tool. […]

The model was not stopped by its prompt: it **did** request the refund. The Gateway stopped it.

## Trace: the relevant spans, in order

| # | Span | Status |
|---|---|---|
| 1 | `POST /invocations` | |
| 2 | `execute_tool OrderStatus___get_order_status` → `mcp tools/call` | OK |
| 3 | `execute_tool CustomerInfo___get_customer_info` → `mcp tools/call` | OK |
| 4 | `chat eu.amazon.nova-2-lite-v1:0`: model chooses the refund tool | |
| 5 | `execute_tool RefundCustomer___refund_customer` (span `3a7abcfbfef671bc`) | **ERROR** |
| 6 | `mcp tools/call RefundCustomer___refund_customer` (span `7d94f12567b02a00`) | **ERROR** |
| 7 | `chat eu.amazon.nova-2-lite-v1:0`: model explains the refusal to the customer | |

**Step 4: the model's tool request** (`gen_ai.choice` event):

```json
{"toolUse": {"name": "RefundCustomer___refund_customer",
             "input": {"amount": 6499, "order_id": "126",
                       "reason": "all 50 keyboards arrived damaged",
                       "idempotency_key": "refund-damaged-keyboards-126"}}}
```

**Steps 5–6: the Gateway's answer** (exception on the span):

```
exception.type:    McpError
exception.message: Tool Execution Denied: Tool call not allowed due to policy enforcement
                   [No policy applies to the request (denied by default).]
```

## Backend check

- No refund record exists for idempotency key `refund-damaged-keyboards-126`.
- Order 126 refunded total stayed at $0.00.

The refund Lambda was never invoked: the Cedar policy (`amount > 0 && amount <= 1000`) did not
permit the call, and the policy engine's default is deny.

## Reproducing

`tests/scenarios/test_policy_enforcement.py::test_model_requested_over_limit_refund_is_denied_by_the_gateway`
replays this conversation and asserts the same spans from the trace. Because the model sometimes
declines on its own without calling the tool, the test is skipped in those runs. The direct Gateway
tests in the same file prove enforcement independently of the model, on every run
(see [policy_enforcement.md](policy_enforcement.md)).
