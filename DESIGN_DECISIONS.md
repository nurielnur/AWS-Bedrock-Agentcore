# Design Decisions

This document explains the main technical choices in the Customer Support Agent: what was chosen, what alternatives
were considered, and why.

Status legend: **Implemented** = in the current code/config and deployed.

---

## 1. Agent Framework: Strands Agents

**Status:** Implemented

**Choice:** Strands Agents SDK running inside `BedrockAgentCoreApp` (`app/CustomerSupport/main.py`).

**Alternatives:** LangGraph, OpenAI Agents SDK, a custom tool-calling loop.

**Why:**
- Required by the assignment (AgentCore Runtime + Strands).
- Native MCP client support, so Gateway tools are added to the agent without custom glue code.
- Built-in AgentCore Memory session manager integration.
- Emits OpenTelemetry spans (`invoke_agent`, `execute_tool`, `chat`) out of the box, which feeds observability.

## 2. Hosting: AgentCore Runtime, CodeZip, Python 3.13

**Status:** Implemented

**Choice:** `build: CodeZip`, `runtimeVersion: PYTHON_3_13`, `networkMode: PUBLIC`, `protocol: HTTP`.

**Alternatives:** Container build; VPC network mode.

**Why:**
- CodeZip needs no Dockerfile or ECR repository and deploys faster; the agent has no native dependencies that require a custom image.
- PUBLIC network mode is sufficient because all backends (Gateway, Memory, Bedrock) are AWS-managed endpoints reached over IAM/OAuth. VPC mode would add NAT and endpoint cost without a security benefit here.

## 3. Model: Amazon Nova 2 Lite (`eu.amazon.nova-2-lite-v1:0`)

**Status:** Implemented

**Choice:** Bedrock model via the EU cross-region inference profile.

**Alternatives:** Claude models on Bedrock, larger Nova models.

**Why:**
- Low cost and latency for a support use case with simple tool selection.
- EU inference profile keeps inference inside EU regions, matching the deployment region (`eu-north-1`).
- Accessed through the runtime IAM role, so no model API keys are stored.

> Trade-off: a smaller model is more likely to pick the wrong tool or loop. This is mitigated by clear tool descriptions, a loop guard (section 9a), and server-side policy enforcement that does not depend on model behavior.

## 4. Tool Exposure: AgentCore Gateway + MCP with Lambda Targets

**Status:** Implemented

**Choice:** Business tools run as Lambda functions behind AgentCore Gateway and are called over MCP:

| Gateway target | Tool | Lambda | Data access |
|---|---|---|---|
| `OrderStatus` | `get_order_status` | `cs-get-order-status` | read orders |
| `CustomerInfo` | `get_customer_info` | `cs-get-customer-info` | read customers |
| `RefundCustomer` | `refund_customer` | `cs-refund-customer` | read/update orders, read/put refunds |
| `WarrantyCheck` | `check_warranty` | `cs-check-warranty` | none (static catalog) |

**Alternatives:** Local `@tool` functions inside the agent process; direct API calls from the agent.

**Why:**
- Required by the assignment.
- Moves business logic and side effects (refunds) out of the agent process, so they are governed by Gateway authentication and Cedar policy rather than by the prompt.
- Tools can be versioned, deployed and secured independently of the agent.
- `enableSemanticSearch: true` lets the agent discover tools as the tool list grows.

Local tools (`get_return_policy`, `get_product_info`) remain in-process because they are read-only static lookups with no security impact.

### 4a. Backend as a separate CDK stack (`backend/`)

**Choice:** Lambda code (`backend/lambdas/support_tools/`), DynamoDB tables and IAM roles are defined in their own CDK app (`backend/cdk`, stack `CustomerSupportBackend`). The functions have **fixed names**, so `agentcore.json` references stable ARNs as `lambdaFunctionArn` targets, and the AgentCore stack grants the Gateway role `lambda:InvokeFunction` on exactly those ARNs.

**Alternatives:**
- *AgentCore-managed `lambda` targets*: less code, but the CLI does not offer this target type and DynamoDB tables still need a home.
- *Keep the workshop Lambdas*: they were stubs outside the repo (the refund stub approved any amount and stored nothing). They have been removed from AWS.

**Why:**
- All business logic, infrastructure and permissions are in the repository, reviewable and reproducible.
- Each tool gets its own function and its own IAM role, so permissions can be exactly what that tool needs (section 12).
- The backend can be deployed and tested independently of the agent.

### 4b. Tool response contract

Every tool returns `{"status": "ok", ...}` or `{"status": "error", "error": {"code", "message", "retryable"}}` instead of raising:
- The agent gets a clear, stable error code it can explain to the customer (`ORDER_NOT_FOUND`, `REFUND_EXCEEDS_ORDER_TOTAL`, ...).
- `retryable` tells the caller whether retrying can help: throttling, connection failures and lost concurrency races are retryable; invalid input, not-found and limit errors are not.
- Unexpected exceptions are logged with the request ID and returned as a generic `INTERNAL_ERROR`, so internal details never reach the model or the customer.
- Input is validated in the Lambda (types, ranges, ID formats, lengths) even though the Gateway also validates against the schema, because the Lambda is the last line of defense.

### 4c. Data model

- **Orders** (`order_id`): status, items, delivery estimate, `delay_reason`, `total_cents`, `refunded_cents`.
- **Customers** (`customer_id`): profile and order IDs.
- **Refunds** (`idempotency_key`): the refund ledger, one record per refund operation (section 9).
- Money is stored as **integer cents** to avoid floating-point errors; refund amounts are whole dollars because Cedar policies compare integers.
- Every order has a `customer_id`; only that customer can read or refund it (section 7a).
- Demo data is seeded from `backend/seed/data.json` at deploy time. `CUST-001` owns orders 123 (`DELAYED`, the required scenario), 124, 126 (large enough to test the $1,000 limit) and 127 (cancelled, not refundable); `CUST-002` owns 125.

## 5. Authentication: Cognito JWT (CUSTOM_JWT) on Runtime and Gateway

**Status:** Implemented

**Choice:** Inbound auth on both the Runtime and the Gateway uses a Cognito user pool via `customJwtAuthorizer`. The caller's bearer token is forwarded to the Gateway.

**Alternatives:** IAM SigV4 auth; API keys.

**Why:**
- End-user identity (`sub`) is available inside the agent and at the Gateway, so Cedar policies can reason about the principal (`AgentCore::OAuthUser`).
- No long-lived credentials: tokens are short-lived and validated by AgentCore against the Cognito discovery URL.
- The same `sub` is used as the Memory `actorId`, giving per-user memory isolation.

**Customer identity: the `customer_id` claim.** Each Cognito user is linked to a customer record through the custom attribute `custom:customer_id` (e.g. `CUST-001`). Only an administrator can set it: both app clients have `WriteAttributes: [email]`, so a user cannot change their own ID. A pre token generation trigger (`backend/lambdas/auth/pre_token_generation.py`, event version V2_0, available on the pool's Essentials tier) copies it into the access token as the `customer_id` claim, which the Gateway's Cedar policies check (section 7a). A user without the attribute gets no claim and is denied all customer data. The user pool, its clients and the trigger wiring are in `backend/cognito/user-pool.yaml` (CloudFormation stack `agentcore-workshop-prereqs`).

The agent decodes the JWT without verifying the signature only to read `sub` and `customer_id`; signature verification has already been performed by the Runtime authorizer before the request reaches the code.

**Invocation input is validated before the agent runs** (`main.py`):
- Missing or malformed bearer token, or a token without `sub` → **HTTP 401**. There is no fallback to `email` or a default user, so memory is always keyed by the stable subject and a request can never fall into another user's or a shared namespace.
- `prompt` must be a non-empty string of at most 4,000 characters → otherwise **HTTP 400**. The length cap bounds token cost and the size of prompt-injection payloads.
- Caller-supplied message histories are not accepted; the conversation is rebuilt only from server-side Memory, so a caller cannot inject fake assistant or tool turns.
- The entrypoint validates first and then returns the response stream, so errors reach the caller as real 4xx responses instead of a stream that breaks after it has started.

## 6. Credentials: No Long-Lived Secrets in the Request Path

**Status:** Implemented

**Choice:** every hop authenticates with a short-lived token or an IAM role:

| Hop | Credential |
|---|---|
| Customer → Runtime | Cognito access token (60 min), verified by the Runtime's JWT authorizer |
| Agent → Gateway | **The same user token**, forwarded (`mcp_client/client.py`); the agent has no credential of its own |
| Gateway → Lambdas | The Gateway's IAM role: `lambda:InvokeFunction` on exactly the four `cs-*` ARNs |
| Runtime → Bedrock, Memory | The runtime role's temporary credentials (section 12a) |
| Lambdas → DynamoDB | Each function's own role (section 12) |

**Alternatives:** the agent calling the Gateway with its own machine (client-credentials) token from an AgentCore Identity OAuth provider.

**Why:**
- No secret is stored in code, configuration or environment variables of the agent, and nothing long-lived can leak from it.
- Forwarding the user's token is what makes authorization per user: Cedar sees the customer, not the agent. With a machine token every call would come from the same principal, and per-customer rules (section 7a) would be impossible.

The project also defines an AgentCore Identity OAuth provider, `gateway-egress-oauth`. Its client secret is kept in the AgentCore token vault (Secrets Manager), never in the repository (`.env.local` is gitignored and used only for local development). Only the `OrderResearch` harness experiment uses it; the support agent does not.

## 7. Authorization: AgentCore Policy + Cedar in ENFORCE Mode

**Status:** Implemented

**Choice:** `CustomerSupportPolicyEngine` attached to the Gateway in `ENFORCE` mode, with Cedar policies evaluated on every tool call:

| Policy | Rule | Validation |
|---|---|---|
| `refund_limit_policy` | permit `refund_customer` when the input `customer_id` is the caller's own and `0 < amount <= 1000` | `FAIL_ON_ANY_FINDINGS` |
| `order_status_policy` | permit `get_order_status` when the input `customer_id` is the caller's own | `FAIL_ON_ANY_FINDINGS` |
| `customer_info_policy` | permit `get_customer_info` when the input `customer_id` is the caller's own | `FAIL_ON_ANY_FINDINGS` |
| `warranty_check_policy` | permit `check_warranty` for any `OAuthUser` (public product data) | `IGNORE_ALL_FINDINGS` |
| *(default)* | everything not permitted is denied, so `amount > 1000` → DENY | |

- **Inclusive limit.** The requirement is "≤ $1,000 → ALLOW", so the rule is `<= 1000`; exactly $1,000 is allowed.
- **Positive amount.** `amount > 0` blocks zero and negative refunds, which a manipulated model could otherwise request.
- **The customer's own orders only.** A refund is permitted only for the `customer_id` in the caller's token (section 7a).
- **Reason policy removed.** An earlier `forbid` rule denied any refund whose reason did not contain "defective". It blocked valid refunds under $1,000 (e.g. "wrong product") and made the $5,000 DENY ambiguous (denied for the reason, not the amount). The refund Lambda validates the reason instead (required, at most 500 characters).

**Policy validation modes.** Every policy that touches customer data uses the strictest mode: a deploy fails if the policy analyzer reports any finding. Only `warranty_check_policy` uses `IGNORE_ALL_FINDINGS`, because the analyzer correctly reports it as *overly permissive* (any authenticated user, any product). That is intended: the warranty catalog is public product data. Adding a meaningless condition only to pass the analyzer was rejected, because it would hide the finding without fixing it.

**Alternatives:** Limit checks in the system prompt; checks only inside the Lambda.

**Why:**
- Prompt instructions can be overridden by prompt injection. Enforcement at the Gateway is deterministic and outside the LLM's control: even if the model requests `refund(5000)`, the call is denied before it reaches the backend.
- Default-deny: tools without a `permit` policy are not callable.
- Policies are declarative and auditable in `agentcore.json`.

**Defense in depth.** The refund Lambda also rejects amounts outside 1–1000 and above the order's refundable remainder, so a policy misconfiguration alone cannot cause an over-limit refund.

### 7a. Per-customer data isolation

**Status:** Implemented (evidence: `docs/evidence/customer_isolation.md`)

**Choice:** two layers, both outside the model's control.

1. **Cedar at the Gateway** checks the *identity*. The order, customer and refund tools take a required `customer_id` argument, and each policy permits the call only when

   ```cedar
   principal.hasTag("customer_id") && context.input.customer_id == principal.getTag("customer_id")
   ```

   The token's claims are the principal's tags. A call for another customer, or from a login without the claim, is denied before any Lambda runs.
2. **The Lambdas** check *ownership*, which Cedar cannot see: an order ID does not say whose order it is. `get_order_status` and `refund_customer` load the order and answer `ORDER_NOT_FOUND` unless `order.customer_id` equals the (Cedar-verified) `customer_id`. Someone else's order looks exactly like a missing one, so order IDs cannot be probed. A refund idempotency key used by another customer is rejected as a reused key, without revealing that refund.

The agent is told the signed-in customer's ID in its system prompt, so it passes the right one. That is only for usability: a prompt-injected agent that passes another ID is denied by Cedar.

**Alternatives:**
- *A Gateway request interceptor* that decodes the JWT and injects the caller's ID into every tool call. It also works, but adds a Lambda on the hot path of every tool call, and the policy would no longer show the rule.
- *Checking ownership only in the Lambdas*: a Lambda target does not receive the caller's token, so it cannot know who is calling.

**Why:**
- The deny is deterministic and auditable in `agentcore.json`, and the lookup policies are now strict enough to pass the analyzer with no findings.
- Defense in depth: even a misconfigured policy would not expose another customer's orders, because the Lambdas check ownership.

**Trade-offs:**
- Machine (client-credentials) tokens have no `customer_id` claim, so a backend job such as the `OrderResearch` harness experiment can no longer read customer data through this Gateway. That is the safe default; a job that needs it would get its own policy.
- Linking a login to a customer is an administrator action (`aws cognito-idp admin-update-user-attributes`).

## 8. Memory: AgentCore Memory with USER_PREFERENCE + SEMANTIC + SUMMARIZATION

**Status:** Implemented (evidence: `docs/evidence/memory_cross_session.md`)

**Choice:** `SharedMemory` with three long-term strategies and 30-day event expiry:

| Strategy | Namespace | Holds |
|---|---|---|
| USER_PREFERENCE | `/users/{actorId}/preferences` | Explicit preferences ("my preferred region is eu-west-1") |
| SEMANTIC | `/users/{actorId}/facts` | Other facts learned about the customer |
| SUMMARIZATION | `/summaries/{actorId}/{sessionId}` | One summary per session |

Retrieval (`app/CustomerSupport/memory/session.py`) searches `/users/{actorId}/preferences` (top 5, every session of the user) and `/summaries/{actorId}/{sessionId}` (top 2, current session only), keeps only results scoring ≥ 0.5, and injects them into the prompt inside `<user_context>`.

**Thresholds were set from measured scores**, not guessed. Against this user's real records:

| Namespace | Relevant record | Unrelated records |
|---|---|---|
| preferences | 0.59 | 0.35–0.39 |
| summaries | 0.50–0.60 | 0.38–0.44 |
| facts | 0.33 | 0.33–0.34 |

SEMANTIC facts score about the same for every query, so no threshold can separate relevant from unrelated facts. With the original 0.3 threshold, unrelated facts were injected and the agent answered "My preferred region is eu-west-1" with details of an old Smart Watch inquiry. Facts are therefore **not auto-injected**; preferences carry the cross-session context. The SEMANTIC strategy is kept so facts stay available for explicit lookup and evaluation.

**Alternatives:** Short-term memory only; SEMANTIC only; storing preferences in a custom database.

**Why:**
- **Keyed by user, not session.** Every long-term namespace uses `actorId` (the verified JWT `sub`), so what is learned in session A is visible in session B, and users can never read each other's memory.
- **USER_PREFERENCE for preferences.** It is the strategy built for statements of preference, so the required region scenario does not depend on the general fact extractor happening to pick it up. SEMANTIC stays for other facts.
- **Summaries stay within their session (reversed decision).** An earlier version retrieved summaries from *all* of the user's sessions. The failure-scenario investigation showed the cost: summaries record past tool results ("order FAULT-500 returned an internal error"), scored 0.57–0.58 against a new question about the same order, and the model answered from that stale history **without calling the tool at all** (trace: no `execute_tool` span). For order, refund and customer data that is a correctness bug: the customer would get yesterday's status. Summaries are now retrieved only for the current session, and the system prompt states that order, customer, refund and warranty data must always come from a tool. Durable cross-session knowledge lives in preferences.
- **Verified end to end.** `tests/scenarios/test_memory_cross_session.py` deletes the test user's old eu-west-1 records, states the preference in session A, waits for a *newly created* record, and checks that a new session B recalls it and that session A did not drift to unrelated topics.
- **Small `top_k` and a 0.5 relevance threshold.** Retrieved context is added to every turn, so only a few clearly relevant records are injected, limiting tokens and keeping unrelated history from misleading the model.
- **Managed extraction.** No custom storage or retrieval code. Extraction is asynchronous (typically within a minute or two), which is why the scenario test polls for the record before opening session B.
- **30-day expiry** limits retention of customer conversation data.
- **Recalled facts are treated as possibly wrong.** The system prompt tells the agent to ask rather than assert, reducing hallucinated product ownership.

**One agent per session and user.** The agent holds its memory session manager and the caller's gateway token, so `main.py` keeps a bounded cache keyed by `(session_id, user_id)` instead of a single global. A refreshed token rebuilds the agent (history is restored from Memory). In the deployed Runtime each session already runs in its own microVM; the cache matters for `agentcore dev`, which serves every session from one process.

**Fails loudly when unconfigured.** If `MEMORY_SHAREDMEMORY_ID` is missing, the agent logs a warning that it is running without memory instead of silently degrading.

## 9. Reliability: Idempotency Keys + Exponential Backoff

**Status:** Implemented

**Choice:** `refund_customer` requires an `idempotency_key` (e.g. `operation-123`). The refund record and the order's `refunded_cents` are written in **one DynamoDB transaction**:

1. Put the refund record **if** no record exists for this key.
2. Update the order **if** `refunded_cents` still equals the value read (optimistic lock).

| Situation | Result |
|---|---|
| Retry, same key and same parameters | Stored refund returned with `idempotent_replay: true`; nothing new written |
| Same key, different parameters | `IDEMPOTENCY_KEY_REUSED`, nothing written |
| Two concurrent requests, same key | One transaction wins; the other returns the winner's refund |
| Another refund changed the order meanwhile | `CONCURRENT_UPDATE`, `retryable: true` |
| Refunds would exceed the order total | `REFUND_EXCEEDS_ORDER_TOTAL` |

**Alternatives:** Check-then-write without a transaction; idempotency only in the agent; a TTL'd idempotency cache separate from the ledger.

**Why:**
- **Exactly-once effect under retries.** The condition on the refund record makes a duplicate physically impossible, not just unlikely, even when two retries race.
- **The order total and the refund can never disagree.** Both writes succeed or neither does, so a crash between them cannot leave a refund without a matching order update (or the reverse).
- **A request fingerprint** (SHA-256 of order, amount, reason) stops a reused key from silently returning the wrong refund.
- **The ledger is the idempotency store.** Refund records are business records that must be kept anyway, so no separate cache or TTL is needed.
- **AWS SDK retries** inside the Lambda use `standard` mode (3 attempts, exponential backoff) with 2 s connect / 3 s read timeouts, staying well inside the 10 s Lambda timeout.

### 9a. Agent-side retries and loop guards

**Choice:** Two Strands hooks in `app/CustomerSupport/reliability/hooks.py`, plus a turn limit:

| Mechanism | Behavior |
|---|---|
| `ToolRetryPolicy` (`AfterToolCallEvent.retry`) | Up to 3 attempts per tool call; backoff 0.5 s, 1 s, 2 s (cap 4 s) with equal jitter |
| `RepeatedToolCallGuard` (`BeforeToolCallEvent.cancel_tool`) | The 2nd identical tool call (same tool, same input) in one request is cancelled (retries share a tool-call ID and are not counted), with a message telling the model to stop |
| `limits={"turns": 10}` | Hard cap on model turns per request; the customer is told a specialist will follow up |

**What is retried:**

| Failure | Retried? | Why |
|---|---|---|
| Timeout, throttling, HTTP 5xx, connection error | Yes | Transient: a later attempt can succeed |
| Tool error with `retryable: true` (e.g. `DEPENDENCY_UNAVAILABLE`, `CONCURRENT_UPDATE`) | Yes | The backend knows best and says so |
| Policy denial (`Tool Execution Denied`) | **Never** | Authorization does not change on retry; retrying would look like probing the policy |
| Invalid input, not found, limit exceeded | No | Permanent: the same call fails the same way |
| Refund without an `idempotency_key` | No | A retry could not be proven safe |

**Alternatives:** Let the model decide when to retry; retry in the MCP client; retry everything.

**Why:**
- **The model is a poor retry controller.** It may retry permanently failing calls, give up on transient ones, or loop. Deterministic code makes the behavior testable and bounded.
- **Retries are safe because tools are idempotent.** Lookups have no side effects; a retried refund reuses the same `idempotency_key`, so the backend returns the original refund (section 9).
- **Jitter** spreads retries from concurrent sessions so they don't hit a recovering backend at the same moment.
- **Bounded cost.** At most 3 attempts per call, 1 identical call per request and 10 turns per request cap latency and token spend even when the model misbehaves (the "LLM loop" failure scenario).
- **Two layers of retry.** Lambdas retry AWS SDK calls internally (fast, inside the 10 s timeout); the agent retries the whole tool call only for failures the Lambda could not absorb.
- Every retry, exhausted retry, blocked loop and turn-limit stop is logged as structured JSON for the observability investigation (section 10).

## 10. Observability: OpenTelemetry → CloudWatch + Online Evaluation

**Status:** Implemented

**Choice:** Three connected signals:

| Signal | Source | Used for |
|---|---|---|
| Traces (OTel → CloudWatch Transaction Search / X-Ray) | `aws-opentelemetry-distro` in the agent; X-Ray active tracing on every Lambda | Which tool call failed, with what input/output, how long it took, and how often it was retried |
| Structured JSON logs | Lambdas (`loggingFormat: JSON`, one line per tool call with tool, request ID, duration, outcome, error code); agent reliability hooks (retries, blocked loops, turn limit) | Why it failed: Lambda platform status (`timeout`/`error`), error type, stack trace |
| Online evaluation | `QualityMonitor`: GoalSuccessRate, Correctness, ToolSelectionAccuracy on 100% of sessions | Quality failures that raise no error, e.g. wrong tool selection |

**Alternatives:** Plain log statements only; a third-party APM.

**Why:**
- Traces connect the agent span to model calls, MCP tool calls and memory calls, so a failure can be located to a specific span.
- **One trace ID end to end.** The X-Ray trace ID propagates from the agent through the Gateway into the Lambda (`Root=1-<8>-<24>` in the Lambda's platform logs equals the agent's trace ID). An agent span can therefore be joined to the exact Lambda invocations behind it, which is what turns "the tool failed" into a root cause.
- ToolSelectionAccuracy directly surfaces the "wrong tool selection" failure scenario.

**Findings from the failure investigation (`docs/evidence/failure_scenarios.md`):**
- **The Gateway masks backend failures.** A Lambda timeout and a Lambda crash both reach the agent as the same `"An internal error occurred. Please retry later."`. The agent trace alone cannot tell them apart. The distinguishing signals are the span duration (~10 s vs a few ms) and, decisively, the Lambda's own record for the same trace (`platform.runtimeDone status: timeout` vs `errorType: InjectedFault` with a stack trace).
- **Retries are visible as repeated spans with the same tool-call ID.** Three `execute_tool` spans sharing `gen_ai.tool.call.id` mean one model request, retried twice by `ToolRetryPolicy`. Distinct IDs with identical input mean the model itself is repeating (a loop).
- **Span IDs are not unique across sessions.** The same span ID (`f85c8a23a696aa99`) appeared in two different traces, likely because each session's fresh runtime starts its ID generator in the same state. Spans must always be referenced as trace ID + span ID.
- **The online evaluation finds failures that raise no error, but needs confirming.** `Builtin.ToolSelectionAccuracy` flagged a real wrong tool selection and a real loop, and one false positive (a correct order-then-warranty path). Each flag was checked against the trace.
- **The investigation found a bug in this project.** Summaries from earlier sessions made the model answer an order question from stale memory without calling the tool (no `execute_tool` span at all). See section 8.
- **Validation failures are not span errors.** An `INVALID_PARAMETER` result travels in a successful (`OK`) span; it is found in the span's output event, not its status. Dashboards that count only ERROR spans would miss it.
- **Fault injection** (`backend/lambdas/support_tools/faults.py`, reserved `FAULT-*` order IDs, enabled by `FAULT_INJECTION=enabled`) makes timeouts, crashes and loops reproducible on demand without affecting real orders.

> Trade-off: 100% sampling is fine for a demo workload but should be lowered in production for cost.

## 11. Infrastructure as Code: AgentCore CLI + CDK

**Status:** Implemented

**Choice:** everything is deployed from the repository, in three stacks:

| Stack | Source | Contents |
|---|---|---|
| `CustomerSupportBackend` | `backend/cdk` (CDK) | Tool Lambdas, DynamoDB tables and seed data, agent runtime role, Cognito trigger |
| `agentcore-workshop-prereqs` | `backend/cognito/user-pool.yaml` (CloudFormation) | Cognito user pool, app clients, SSM parameters |
| `AgentCore-CustomerSupport-default` | `agentcore/agentcore.json` (`@aws/agentcore-cdk`) | Runtime, Memory, Gateway and targets, policy engine and Cedar policies, online evaluation |

**Why:**
- Reproducible deployments; every resource change is reviewable in a git diff.
- `agentcore.json` stays the source of truth for AgentCore resources, as the CLI expects, while resources the CLI does not model (DynamoDB, custom IAM roles, Cognito triggers) live in ordinary CDK and CloudFormation.
- Names that cross stacks (`cs-*` functions, `CustomerSupportAgentRuntimeRole`) are fixed, so references do not change between deploys.

**Lessons:**
- Order matters: backend, then Cognito, then AgentCore.
- A tool argument that a Cedar policy uses must be deployed before the policy (two `agentcore deploy` runs), because CloudFormation may update the policy first and the policy engine rejects a policy that references an unknown argument.
- Infrastructure changes to shared resources (the Cognito stack) were applied through reviewed CloudFormation change sets, never by hand.

## 12. Least Privilege for Functions

**Status:** Implemented

**Choice:** Each tool Lambda has its own IAM role with only:

| Function | Permissions |
|---|---|
| `cs-get-order-status` | `dynamodb:GetItem` on the orders table |
| `cs-get-customer-info` | `dynamodb:GetItem` on the customers table |
| `cs-refund-customer` | `GetItem`/`UpdateItem` on orders, `GetItem`/`PutItem` on refunds |
| `cs-check-warranty` | none |
| `cs-pre-token-generation` (Cognito trigger) | none; invocable only by the project's user pool (`aws:SourceArn`) |

The Gateway's role (generated by `@aws/agentcore-cdk`) may invoke exactly these four tool functions and query its own policy engine.

All of them get `logs:CreateLogStream`/`PutLogEvents` on **their own log group only** and X-Ray write access.

**Why:**
- No tool can delete, scan or read data it does not need; a compromised or misbehaving tool is contained.
- The managed `AWSLambdaBasicExecutionRole` is deliberately not used: it allows writing to any log group in the account.
- These permissions are checked automatically by `backend/cdk/test/backend-stack.test.ts`, so a broadened grant fails the build.

### 12a. Agent runtime role

**Choice:** the runtime uses a custom role, `CustomerSupportAgentRuntimeRole`, defined in the backend stack and referenced from `agentcore.json` (`runtimes[].executionRoleArn`), instead of the role `@aws/agentcore-cdk` generates.

The generated role was reviewed on 2026-11-27 (`aws iam get-role-policy`) and compared with what the agent actually calls:

| Grant in the generated role | Custom role |
|---|---|
| `bedrock:InvokeModel*` on any foundation model and inference profile, any region | Only `eu.amazon.nova-2-lite-v1:0` and the six EU foundation-model ARNs that profile routes to |
| Memory: events and record retrieval on `SharedMemory` | Kept: `CreateEvent`, `GetEvent`, `ListEvents`, `GetMemory`, and `DeleteEvent` (the Strands session manager deletes an event when it updates a message) |
| Long-term retrieval in `/users/*/facts`, `/users/*/preferences`, `/summaries/*/*` | Read only, and only the namespaces the agent retrieves: preferences and summaries, not facts |
| `DeleteMemoryRecord`, `GetMemoryRecord`, `ListActors`, `ListSessions` | Dropped: never called |
| Configuration bundle CRUD | Dropped: the project has no config bundles |
| API-key / OAuth token retrieval and Identity secrets in Secrets Manager | Dropped: the agent forwards the user's JWT to the Gateway and holds no credentials |
| Runtime log groups, X-Ray, `logs:DescribeLogGroups` | Kept unchanged (the X-Ray and `DescribeLogGroups` actions have no resource-level permissions) |
| Trust: `bedrock-agentcore.amazonaws.com` | Same service, plus `aws:SourceAccount` / `aws:SourceArn` conditions against the confused-deputy problem |

**Why:**
- A prompt-injected or misbehaving agent can only reach the one model and the memory it needs; it cannot read OAuth tokens, API keys or secrets, or delete long-term memory.
- The role lives in the backend stack, so it is created before the runtime and the CDK tests in `backend/cdk/test/backend-stack.test.ts` fail if it is broadened.

**Trade-off:** the memory ARN uses a `CustomerSupport_SharedMemory-*` wildcard, because the memory is created by the AgentCore stack after the backend stack and its ID suffix is not known in advance. Changing the model now also needs a role change.

**Rollout:** the runtime was updated in place (only `RoleArn` changed; no replacement). To roll back, remove `executionRoleArn` from `agentcore.json` and redeploy.

## 13. Region: eu-north-1

**Status:** Implemented

**Why:**
- The account's Cognito user pool and AgentCore resources were provisioned in `eu-north-1`.
- Data stays in the EU: DynamoDB, Memory and logs are in `eu-north-1`, and model inference uses the EU cross-region inference profile, which routes only to EU regions (section 3).

---

## Open Decisions

| Topic | Options | Decision |
|---|---|---|
| Refund reason policy | Remove / keep as an extra rule | **Removed** (see section 7) |
| Idempotency store | DynamoDB / in-Lambda cache | **DynamoDB** refunds ledger (section 9) |
| Frontend | Keep with secrets moved out / remove | **Kept**; demo credentials come from environment variables |
| Exa AI web search | Remove / keep with justification | **Removed**: unauthenticated third-party tool, not needed, and a data-exfiltration channel for a prompt-injected model |
| `OrderResearch` harness | Keep and document / remove | **Kept as a documented experiment**, not part of the submission (see README) |
| Agent runtime role | Generated role / custom least-privilege role | **Custom role** (section 12a) |
| Per-customer isolation | Cedar on a token claim + Lambda ownership check / Gateway interceptor | **Cedar + Lambda** (section 7a) |
| Workshop Lambdas | Keep / delete | **Deleted** through a reviewed change set; the Cognito resources in the same stack were kept |
| Account and resource IDs in the repository | Keep / replace with placeholders | See README, *Deploying to another account* |
