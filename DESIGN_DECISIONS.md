# Design Decisions

This document explains the main technical choices in the Customer Support Agent: what was chosen, what alternatives
were considered, and why. It is updated as each phase of [PLAN.md](PLAN.md) is completed.

Status legend: **Implemented** = in the current code/config. **Planned** = decided, not yet built.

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

> Trade-off: a smaller model is more likely to pick the wrong tool or loop. This is mitigated by clear tool descriptions, a loop guard (Planned, PLAN 3.4), and server-side policy enforcement that does not depend on model behavior.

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
- *Keep the workshop Lambdas*: they were stubs outside the repo (the refund stub approved any amount and stored nothing).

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
- Demo data is seeded from `backend/seed/data.json` at deploy time. Order 123 is `DELAYED` (the required scenario); order 126 is large enough to test the $1,000 limit; order 127 is cancelled (not refundable).

## 5. Authentication: Cognito JWT (CUSTOM_JWT) on Runtime and Gateway

**Status:** Implemented

**Choice:** Inbound auth on both the Runtime and the Gateway uses a Cognito user pool via `customJwtAuthorizer`. The caller's bearer token is forwarded to the Gateway.

**Alternatives:** IAM SigV4 auth; API keys.

**Why:**
- End-user identity (`sub`) is available inside the agent and at the Gateway, so Cedar policies can reason about the principal (`AgentCore::OAuthUser`).
- No long-lived credentials: tokens are short-lived and validated by AgentCore against the Cognito discovery URL.
- The same `sub` is used as the Memory `actorId`, giving per-user memory isolation.

The agent decodes the JWT without verifying the signature only to read `sub`; signature verification has already been performed by the Runtime authorizer before the request reaches the code.

**Invocation input is validated before the agent runs** (`main.py`):
- Missing or malformed bearer token, or a token without `sub` → **HTTP 401**. There is no fallback to `email` or a default user, so memory is always keyed by the stable subject and a request can never fall into another user's or a shared namespace.
- `prompt` must be a non-empty string of at most 4,000 characters → otherwise **HTTP 400**. The length cap bounds token cost and the size of prompt-injection payloads.
- Caller-supplied message histories are not accepted; the conversation is rebuilt only from server-side Memory, so a caller cannot inject fake assistant or tool turns.
- The entrypoint validates first and then returns the response stream, so errors reach the caller as real 4xx responses instead of a stream that breaks after it has started.

## 6. Outbound Credentials: AgentCore Identity OAuth Provider

**Status:** Implemented

**Choice:** `gateway-egress-oauth` OAuth2 credential provider (client credentials stored in the AgentCore token vault / Secrets Manager).

**Alternatives:** Client secret in environment variables or code.

**Why:**
- Satisfies "do not hardcode long-lived credentials".
- Secrets live in Secrets Manager, are fetched at runtime, and never appear in the repository (`.env.local` is gitignored and used only for local development).

## 7. Authorization: AgentCore Policy + Cedar in ENFORCE Mode

**Status:** Implemented

**Choice:** `CustomerSupportPolicyEngine` attached to the Gateway in `ENFORCE` mode, with Cedar policies evaluated on every tool call:

| Policy | Rule | Validation |
|---|---|---|
| `refund_limit_policy` | permit `refund_customer` when principal is an `OAuthUser` and `0 < amount <= 1000` | `FAIL_ON_ANY_FINDINGS` |
| `order_status_policy` | permit `get_order_status` for any `OAuthUser` | `IGNORE_ALL_FINDINGS` |
| `customer_info_policy` | permit `get_customer_info` for any `OAuthUser` | `IGNORE_ALL_FINDINGS` |
| `warranty_check_policy` | permit `check_warranty` for any `OAuthUser` | `IGNORE_ALL_FINDINGS` |
| *(default)* | everything not permitted is denied, so `amount > 1000` → DENY | |

- **Inclusive limit.** The requirement is "≤ $1,000 → ALLOW", so the rule is `<= 1000`; exactly $1,000 is allowed.
- **Positive amount.** `amount > 0` blocks zero and negative refunds, which a manipulated model could otherwise request.
- **Authenticated principals only.** Refunds, like warranty checks, require a user identity from Cognito.
- **Reason policy removed.** An earlier `forbid` rule denied any refund whose reason did not contain "defective". It blocked valid refunds under $1,000 (e.g. "wrong product") and made the $5,000 DENY ambiguous (denied for the reason, not the amount). The refund Lambda validates the reason instead (required, at most 500 characters).

**Policy validation modes.** The refund policy, which controls money, uses the strictest mode: a deploy fails if the policy analyzer reports any finding. The three read-only lookup policies use `IGNORE_ALL_FINDINGS` because the analyzer correctly reports them as *overly permissive*: any authenticated user may call them for any ID. This was a deliberate trade-off:

> **Known limitation: no per-customer data isolation.** Nothing links a Cognito user to a `customer_id`, so any authenticated user can look up any order or customer profile. Refunds are still bounded by the Cedar limit and the order total. **Planned fix (PLAN 5.7):** add a `customer_id` claim to Cognito users; permit `get_customer_info` only when `context.input.customer_id` matches the token's claim; have the order and refund Lambdas check that the order belongs to the caller. With those conditions the lookup policies can return to `FAIL_ON_ANY_FINDINGS`.
>
> Adding a meaningless condition only to pass the analyzer was rejected: it would hide the finding without fixing it.

**Alternatives:** Limit checks in the system prompt; checks only inside the Lambda.

**Why:**
- Prompt instructions can be overridden by prompt injection. Enforcement at the Gateway is deterministic and outside the LLM's control: even if the model requests `refund(5000)`, the call is denied before it reaches the backend.
- Default-deny: tools without a `permit` policy are not callable.
- Policies are declarative and auditable in `agentcore.json`.

**Defense in depth.** The refund Lambda also rejects amounts outside 1–1000 and above the order's refundable remainder, so a policy misconfiguration alone cannot cause an over-limit refund.

## 8. Memory: AgentCore Memory with USER_PREFERENCE + SEMANTIC + SUMMARIZATION

**Status:** Implemented (live cross-session evidence pending deploy, PLAN 4.1)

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

**Findings from the failure investigation (PLAN 6, `docs/evidence/failure_scenarios.md`):**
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

**Choice:** `agentcore.json` is the source of truth; `@aws/agentcore-cdk` L3 constructs deploy it.

**Why:**
- Reproducible deployments from a single declarative file.
- Resource changes are reviewable in git diffs.

## 12. Least Privilege for Tool Functions

**Status:** Implemented (backend); agent runtime role Planned (PLAN 5.3)

**Choice:** Each tool Lambda has its own IAM role with only:

| Function | Permissions |
|---|---|
| `cs-get-order-status` | `dynamodb:GetItem` on the orders table |
| `cs-get-customer-info` | `dynamodb:GetItem` on the customers table |
| `cs-refund-customer` | `GetItem`/`UpdateItem` on orders, `GetItem`/`PutItem` on refunds |
| `cs-check-warranty` | none |

All of them get `logs:CreateLogStream`/`PutLogEvents` on **their own log group only** and X-Ray write access.

**Why:**
- No tool can delete, scan or read data it does not need; a compromised or misbehaving tool is contained.
- The managed `AWSLambdaBasicExecutionRole` is deliberately not used: it allows writing to any log group in the account.
- These permissions are checked automatically by `backend/cdk/test/backend-stack.test.ts`, so a broadened grant fails the build.

### 12a. Agent runtime role (generated by `@aws/agentcore-cdk`)

Reviewed on 2026-11-27 (`aws iam get-role-policy`):

| Grant | Scope | Assessment |
|---|---|---|
| Memory read/write | `SharedMemory` only; retrieval conditioned | ✅ appropriate |
| Logs | `/aws/bedrock-agentcore/runtimes/*` log groups | ✅ appropriate |
| X-Ray, `logs:DescribeLogGroups` | `*` | ✅ required by the services (no resource-level scoping) |
| `bedrock:InvokeModel*` | any foundation model and inference profile, any region | ⚠️ broader than needed: only `eu.amazon.nova-2-lite-v1:0` is used |
| Configuration bundle CRUD | all bundles | ⚠️ unused: the project has no config bundles |
| `DeleteEvent`, `DeleteMemoryRecord` | `SharedMemory` | ⚠️ unused by the agent |
| API-key / OAuth token retrieval, Identity secrets | all providers | ⚠️ unused: the agent forwards the user's JWT to the Gateway |

No credentials are stored in the agent: model access, memory and logging all use this role's temporary credentials.

**Planned tightening (PLAN 5.3):** supply a custom role through the runtime's `executionRoleArn`, keeping only the ✅ rows and scoping `bedrock:InvokeModel*` to the Nova 2 Lite inference profile and its EU foundation-model ARNs. This is deferred until it can be validated end to end, because a missing permission would take the deployed agent down.

## 13. Region: eu-north-1

**Status:** Implemented

**Why:** *(to be completed: e.g. data residency, account setup)*

---

## Open Decisions

| Topic | Options | Decision |
|---|---|---|
| Refund reason policy | Remove / keep as an extra rule | **Removed** (see section 7) |
| Idempotency store | DynamoDB / in-Lambda cache | TBD (PLAN 3.1) |
| Frontend | Keep with secrets moved out / remove | TBD (PLAN 5.1) |
| Exa AI web search | Remove / keep with justification | **Removed**: unauthenticated third-party tool, not needed, and a data-exfiltration channel for a prompt-injected model |
| `OrderResearch` harness | Keep and document / remove | TBD (PLAN 5.5) |
