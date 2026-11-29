# Customer Support Agent on Amazon Bedrock AgentCore

A production-style customer support agent built with **Strands Agents** on **AgentCore Runtime**. It answers order questions, looks up customers, checks warranties and issues refunds through **AgentCore Gateway (MCP)**. It remembers customer preferences across sessions with **AgentCore Memory**, and refund limits are enforced by **Cedar policies** at the Gateway, not by the prompt.

| Document | Contents |
|---|---|
| [REQUIREMENTS.md](REQUIREMENTS.md) | The assignment |
| [DESIGN_DECISIONS.md](DESIGN_DECISIONS.md) | Why each technical choice was made, with alternatives |
| [PLAN.md](PLAN.md) | Gap analysis and progress, phase by phase |
| [docs/evidence/](docs/evidence/) | Results of the live scenario tests |

## Architecture

```mermaid
flowchart LR
    User([Customer]) -->|Cognito JWT| RT

    subgraph AgentCore
        RT["Runtime<br/>Strands agent<br/>(Nova 2 Lite)"]
        MEM[("Memory<br/>preferences · facts · summaries")]
        GW["Gateway (MCP)<br/>JWT auth"]
        POL{{"Policy engine<br/>Cedar, ENFORCE"}}
    end

    subgraph Backend["Backend stack (backend/cdk)"]
        L1["cs-get-order-status"]
        L2["cs-get-customer-info"]
        L3["cs-refund-customer"]
        L4["cs-check-warranty"]
        DB[("DynamoDB<br/>orders · customers · refunds")]
    end

    RT <-->|per-user namespaces| MEM
    RT -->|MCP tools/call + user JWT| GW
    GW -->|authorize every call| POL
    GW --> L1 & L2 & L3 & L4
    L1 & L2 & L3 --> DB
    RT -. OTel traces .-> CW[(CloudWatch / X-Ray)]
    L1 & L2 & L3 & L4 -. logs + traces .-> CW
```

**A refund request, step by step:**

1. The customer's request reaches the Runtime with a Cognito JWT. The Runtime verifies it and the agent keys memory by the token's `sub`.
2. The agent calls `refund_customer` over MCP, forwarding the user's token to the Gateway.
3. The Gateway authenticates the token and asks the **policy engine**. The refund is permitted only for an authenticated user and `0 < amount <= 1000`; anything else is denied before the Lambda runs.
4. `cs-refund-customer` validates the input again and writes the refund and the order total in **one DynamoDB transaction**, conditional on the `idempotency_key` being new. A retry returns the original refund instead of creating a second one.

## Requirements Coverage

| Requirement | How | Status |
|---|---|---|
| Runtime + Strands | `app/CustomerSupport/main.py` | ✅ |
| Gateway + MCP tools | 4 Lambda targets on `my-gateway-secure` | ✅ |
| Memory across sessions | USER_PREFERENCE strategy, per-user namespaces | ✅ [evidence](docs/evidence/memory_cross_session.md) |
| Identity / IAM, no long-lived credentials | Cognito JWT on Runtime and Gateway; AgentCore Identity OAuth provider; IAM roles | ✅ |
| 2–3 business tools | `get_order_status`, `get_customer_info`, `refund_customer` (+ `check_warranty`) | ✅ [evidence](docs/evidence/business_tools.md) |
| Refund ≤ $1,000 → ALLOW, > $1,000 → DENY | Cedar `refund_limit_policy` + Lambda check | ✅ [evidence](docs/evidence/policy_enforcement.md) |
| Prompt injection cannot bypass authorization | Enforcement at the Gateway, outside the model | ✅ [evidence](docs/evidence/policy_enforcement.md), [LLM → Gateway → DENY trace](docs/evidence/policy_denial_trace.md) |
| Retry does not duplicate a refund | Idempotency key + conditional DynamoDB transaction | ✅ [evidence](docs/evidence/business_tools.md#retry-does-not-create-a-duplicate-refund) |
| Retries with exponential backoff | Agent hook: 3 attempts, jittered backoff, transient errors only; SDK retries in Lambdas | ✅ seen live in [timeout/500 traces](docs/evidence/failure_scenarios.md) |
| Least privilege | One IAM role per tool, exact actions and tables, enforced by tests | ✅ backend; runtime role review pending |
| Observability, 5 failure scenarios | OTel traces + X-Ray + JSON logs + online eval; agent trace joined to Lambda logs by trace ID | ✅ [evidence](docs/evidence/failure_scenarios.md) |

See [PLAN.md](PLAN.md) for the full list.

**Known limitation:** any authenticated user can look up any order or customer, because logins are not yet linked to customer IDs. Refunds are still bounded by policy and by the order total. The fix is planned; see [DESIGN_DECISIONS.md, section 7](DESIGN_DECISIONS.md#7-authorization-agentcore-policy--cedar-in-enforce-mode).

## Repository Layout

```
├── app/CustomerSupport/        Agent (AgentCore Runtime, Strands)
│   ├── main.py                 Entrypoint: input validation, per-session agent, system prompt
│   ├── memory/session.py       Memory namespaces and retrieval thresholds
│   ├── mcp_client/client.py    Gateway MCP client (forwards the user's JWT)
│   └── tool/*_schema.json      Tool schemas for the Gateway targets
├── backend/                    Business tools (separate CDK stack)
│   ├── lambdas/support_tools/  One handler per tool + shared validation/error handling
│   ├── seed/data.json          Demo orders and customers
│   └── cdk/                    Stack: Lambdas, DynamoDB tables, least-privilege roles
├── agentcore/agentcore.json    AgentCore resources: runtime, memory, gateway, Cedar policies
├── tests/
│   ├── unit/                   Offline tests (agent input, memory config, Lambdas on moto, config consistency)
│   └── scenarios/              Live tests against the deployed system; write docs/evidence/
└── docs/evidence/              Scenario results
```

## Tools

| Tool | Example request | Backend |
|---|---|---|
| `get_order_status` | "Why is my order 123 delayed?" | Orders table: status, delivery estimate, delay reason |
| `get_customer_info` | "Look up customer CUST-001" | Customers table |
| `refund_customer` | "Refund $20 for order 124, use key operation-123" | Idempotent; $1–$1,000; never above the order total |
| `check_warranty` | "Is PROD-002 under warranty?" | Static catalog |
| `get_return_policy`, `get_product_info` | "What's the return policy for audio?" | In-process, read-only |

Demo data: order `123` is delayed, `124` delivered, `126` is a large order (for limit tests), and `127` is cancelled (not refundable).

## Deploy

**Prerequisites:** Node.js 20+, Python 3.13 with [uv](https://docs.astral.sh/uv/), the AgentCore CLI, and AWS credentials for the account in `agentcore/aws-targets.json`.

```bash
# 1. Backend: Lambdas, DynamoDB tables and seed data
cd backend/cdk
npm install
npm run deploy

# 2. AgentCore: runtime, memory, gateway, policies
cd ../..
agentcore deploy -y -v
```

The backend must be deployed first, because the Gateway targets reference its Lambda ARNs. Function names are fixed (`cs-*`), so the ARNs in `agentcore.json` don't change between deploys.

Secrets for the OAuth credential provider are read from `agentcore/.env.local`, which is gitignored and never committed.

## Test

```bash
# Offline: agent, memory config, Lambdas (moto), gateway/policy consistency
app/CustomerSupport/.venv/Scripts/python -m pytest tests/unit      # Windows
app/CustomerSupport/.venv/bin/python -m pytest tests/unit          # macOS/Linux

# Backend infrastructure, including least-privilege IAM assertions
cd backend/cdk && npm test
```

Live scenario tests call the deployed agent and check the backend's real state in DynamoDB and Memory. They need a Cognito access token for a test user:

```powershell
$env:CS_BEARER_TOKEN = aws cognito-idp initiate-auth --region eu-north-1 `
  --auth-flow USER_PASSWORD_AUTH --client-id <web-client-id> `
  --auth-parameters USERNAME=<user>,PASSWORD=<password> `
  --query AuthenticationResult.AccessToken --output text
app/CustomerSupport/.venv/Scripts/python -m pytest tests/scenarios -s
```

Each run writes its results to `docs/evidence/`.

## Try It

```bash
agentcore invoke --runtime CustomerSupport --bearer-token <token> "Why is my order 123 delayed?"
```
