# Architecture

The design choices behind each component are explained in [DESIGN_DECISIONS.md](../DESIGN_DECISIONS.md).

## Components

```mermaid
flowchart LR
    User([Customer])

    subgraph Identity["Cognito user pool"]
        POOL["User pool<br/>custom:customer_id"]
        TRIG["cs-pre-token-generation<br/>adds customer_id claim"]
    end

    subgraph AgentCore["Amazon Bedrock AgentCore"]
        RT["Runtime: Strands agent<br/>JWT authorizer · input validation<br/>retry policy · loop guard · turn limit"]
        MEM[("Memory<br/>preferences · facts · summaries<br/>keyed by token sub")]
        GW["Gateway (MCP)<br/>JWT authorizer"]
        POL{{"Policy engine<br/>Cedar, ENFORCE, default deny"}}
        EVAL["Online evaluation<br/>QualityMonitor"]
    end

    BR["Bedrock<br/>Nova 2 Lite (EU profile)"]

    subgraph Backend["Backend (CDK stack CustomerSupportBackend)"]
        L1["cs-get-order-status"]
        L2["cs-get-customer-info"]
        L3["cs-refund-customer"]
        L4["cs-check-warranty"]
        DB[("DynamoDB<br/>orders · customers · refunds")]
    end

    CW[("CloudWatch<br/>logs · X-Ray traces<br/>Transaction Search")]

    User -->|"1 sign in"| POOL
    POOL -->|invokes| TRIG
    POOL -->|"2 access token<br/>sub + customer_id"| User
    User -->|"3 prompt + token"| RT
    RT <-->|retrieve / store| MEM
    RT <-->|model calls<br/>runtime role| BR
    RT -->|"4 MCP tools/call<br/>same user token"| GW
    GW -->|"5 authorize"| POL
    GW -->|"6 invoke<br/>Gateway role"| L1 & L2 & L3 & L4
    L1 -->|GetItem| DB
    L2 -->|GetItem| DB
    L3 -->|transaction| DB
    RT -. OTel spans .-> CW
    GW -. spans .-> CW
    L1 & L2 & L3 & L4 -. JSON logs + X-Ray .-> CW
    CW -. sessions .-> EVAL
```

| Component | Where | Role |
|---|---|---|
| Cognito user pool | `backend/cognito/user-pool.yaml` | Issues the access token. `custom:customer_id` links a login to a customer; only an administrator can set it. |
| Pre token trigger | `backend/lambdas/auth/pre_token_generation.py` | Copies `custom:customer_id` into the access token as the `customer_id` claim. |
| Runtime | `app/CustomerSupport/main.py` | Validates the request, builds one Strands agent per session and user, streams the answer. |
| Reliability hooks | `app/CustomerSupport/reliability/hooks.py` | Retries transient tool failures with backoff, blocks repeated identical calls, caps turns. |
| Memory | `agentcore.json` (`SharedMemory`), `app/CustomerSupport/memory/session.py` | Preferences recalled across sessions; summaries within a session. |
| Gateway | `agentcore.json` (`my-gateway-secure`) | Exposes the Lambdas as MCP tools; validates the token; asks the policy engine about every call. |
| Policy engine | `agentcore.json` (`CustomerSupportPolicyEngine`) | Cedar: own `customer_id` only; refunds $1–$1,000. Everything else is denied. |
| Tool Lambdas | `backend/lambdas/support_tools/` | Validate input, check order ownership, read and write DynamoDB, return a structured result. |
| Observability | CloudWatch, X-Ray, `QualityMonitor` | One trace ID from the agent through the Gateway into the Lambda; online quality evaluation. |

## A refund request

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant CG as Cognito
    participant RT as Runtime (agent)
    participant M as Memory
    participant LLM as Bedrock (Nova 2 Lite)
    participant GW as Gateway
    participant P as Policy engine
    participant L as cs-refund-customer
    participant DB as DynamoDB

    C->>CG: sign in
    CG->>CG: pre token trigger adds customer_id = CUST-001
    CG-->>C: access token (sub, customer_id)
    C->>RT: "Refund $20 for order 124" + token
    RT->>RT: verify JWT, validate prompt (401 / 400 on failure)
    RT->>M: retrieve preferences and session summary (actor = sub)
    RT->>LLM: prompt + tools + "signed-in customer is CUST-001"
    LLM-->>RT: call refund_customer(order 124, $20, customer_id CUST-001, idempotency_key)
    RT->>GW: MCP tools/call with the customer's token
    GW->>P: authorize(principal tags from token, input)
    alt customer_id is not the token's, or amount outside 1–1000
        P-->>GW: DENY
        GW-->>RT: Tool Execution Denied (never retried)
    else permitted
        P-->>GW: ALLOW
        GW->>L: invoke
        L->>DB: get order 124, check owner and refundable remainder
        L->>DB: transaction: put refund IF key is new, update order IF total unchanged
        L-->>GW: status ok, refund record
        GW-->>RT: tool result
    end
    RT->>LLM: tool result
    LLM-->>RT: answer
    RT->>M: store the conversation events
    RT-->>C: streamed answer
```

A retry with the same `idempotency_key` (after a timeout, say) makes the transaction's first
condition fail, and the Lambda returns the stored refund instead of creating a second one.

## Where each control is enforced

The model is treated as untrusted: every control that protects data or money runs outside it.

| Control | Enforced by | Survives a prompt-injected model? |
|---|---|---|
| Only signed-in users | Runtime and Gateway JWT authorizers | Yes |
| Refund limit $1–$1,000 | Cedar policy, and again in the refund Lambda | Yes |
| Own customer data only | Cedar (`customer_id` = token claim), and Lambda ownership check | Yes |
| No duplicate refunds | Conditional DynamoDB transaction on `idempotency_key` | Yes |
| Least privilege | One IAM role per function; custom runtime role | Yes |
| Retry, loop and turn limits | Strands hooks in the agent process | Yes (deterministic code, not the prompt) |
| Answer from live data, not stale memory | System prompt | No, but correctness only: it guards no data or money |

## Deployment

```mermaid
flowchart LR
    subgraph S1["1. CustomerSupportBackend (backend/cdk)"]
        A1["Tool Lambdas · DynamoDB · seed data"]
        A2["CustomerSupportAgentRuntimeRole"]
        A3["cs-pre-token-generation"]
    end
    subgraph S2["2. agentcore-workshop-prereqs (backend/cognito)"]
        B1["User pool · app clients · SSM parameters"]
    end
    subgraph S3["3. AgentCore-CustomerSupport-default (agentcore/agentcore.json)"]
        C1["Runtime · Memory · Gateway + targets<br/>Policy engine · Online evaluation"]
    end
    B1 -->|invokes trigger| A3
    C1 -->|runtime uses role| A2
    C1 -->|targets invoke| A1
    C1 -->|JWT authorizers trust| B1
```

Deploy in the numbered order (see the README). Names that cross stacks (`cs-*` functions,
`CustomerSupportAgentRuntimeRole`) are fixed, so the ARNs in `agentcore.json` are stable.
