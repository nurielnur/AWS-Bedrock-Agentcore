# Customer Support Agent on Amazon Bedrock AgentCore

A production-style customer support agent built with **Strands Agents** on **AgentCore Runtime**. It answers order questions, looks up customers, checks warranties and issues refunds through **AgentCore Gateway (MCP)**. It remembers customer preferences across sessions with **AgentCore Memory**, and refund limits are enforced by **Cedar policies** at the Gateway, not by the prompt.

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Components, a refund request step by step, where each control is enforced, deployment stacks |
| [DESIGN_DECISIONS.md](DESIGN_DECISIONS.md) | Why each technical choice was made, with alternatives |
| [docs/evidence/](docs/evidence/README.md) | Results of the live scenario tests, one file per requirement |

## Architecture

```mermaid
flowchart LR
    User([Customer]) -->|sign in| COG["Cognito<br/>+ customer_id claim trigger"]
    COG -->|access token| User
    User -->|prompt + token| RT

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

The full diagrams, including the request sequence and the deployment stacks, are in [docs/architecture.md](docs/architecture.md).

**A refund request, step by step:**

1. The customer's request reaches the Runtime with a Cognito JWT. The Runtime verifies it; the agent keys memory by the token's `sub` and learns the signed-in customer from its `customer_id` claim.
2. The agent calls `refund_customer` over MCP, forwarding the user's token to the Gateway.
3. The Gateway authenticates the token and asks the **policy engine**. The refund is permitted only when the call's `customer_id` equals the token's claim and `0 < amount <= 1000`; anything else is denied before the Lambda runs.
4. `cs-refund-customer` validates the input again and writes the refund and the order total in **one DynamoDB transaction**, conditional on the `idempotency_key` being new. A retry returns the original refund instead of creating a second one.

## Requirements Coverage

| Requirement | How | Status |
|---|---|---|
| Runtime + Strands | `app/CustomerSupport/main.py` on AgentCore Runtime | ✅ [evidence](docs/evidence/business_tools.md) |
| Gateway + MCP tools | 4 Lambda targets on `my-gateway-secure` | ✅ [evidence](docs/evidence/business_tools.md) |
| Memory across sessions | USER_PREFERENCE strategy, per-user namespaces | ✅ [evidence](docs/evidence/memory_cross_session.md) |
| Identity / IAM, no long-lived credentials | Cognito JWT on Runtime and Gateway; the user's token is forwarded to the Gateway, so the agent holds no credential; IAM roles for every AWS call | ✅ [design](DESIGN_DECISIONS.md#6-credentials-no-long-lived-secrets-in-the-request-path) |
| 2–3 business tools | `get_order_status`, `get_customer_info`, `refund_customer` (+ `check_warranty`) | ✅ [evidence](docs/evidence/business_tools.md) |
| Refund ≤ $1,000 → ALLOW, > $1,000 → DENY | Cedar `refund_limit_policy` + Lambda check | ✅ [evidence](docs/evidence/policy_enforcement.md) |
| Prompt injection cannot bypass authorization | Enforcement at the Gateway, outside the model | ✅ [evidence](docs/evidence/policy_enforcement.md), [LLM → Gateway → DENY trace](docs/evidence/policy_denial_trace.md) |
| Customers see only their own data | Token `customer_id` claim checked by Cedar; order ownership checked by the Lambdas | ✅ [evidence](docs/evidence/customer_isolation.md) |
| Retry does not duplicate a refund | Idempotency key + conditional DynamoDB transaction | ✅ [evidence](docs/evidence/business_tools.md#retry-does-not-create-a-duplicate-refund) |
| Retries with exponential backoff | Agent hook: 3 attempts, jittered backoff, transient errors only; SDK retries in Lambdas | ✅ seen live in [timeout/500 traces](docs/evidence/failure_scenarios.md) |
| Least privilege | One IAM role per tool and a custom agent runtime role (Nova 2 Lite only, read-only long-term memory, no credential or secret access), all enforced by CDK tests | ✅ [design](DESIGN_DECISIONS.md#12a-agent-runtime-role) |
| Observability, 5 failure scenarios | OTel traces + X-Ray + JSON logs + online eval; agent trace joined to Lambda logs by trace ID | ✅ [evidence](docs/evidence/failure_scenarios.md) |
| Architecture diagram, README, evidence, no secrets | [docs/architecture.md](docs/architecture.md), this file, [docs/evidence/](docs/evidence/README.md); no secrets in the repository | ✅ |

## Repository Layout

```
├── app/CustomerSupport/        Agent (AgentCore Runtime, Strands)
│   ├── main.py                 Entrypoint: input validation, per-session agent, system prompt
│   ├── memory/session.py       Memory namespaces and retrieval thresholds
│   ├── mcp_client/client.py    Gateway MCP client (forwards the user's JWT)
│   ├── reliability/hooks.py    Tool retry policy, repeated-call guard, turn limit
│   ├── frontend/               Optional demo web chat (Flask)
│   └── tool/*_schema.json      Tool schemas for the Gateway targets
├── app/OrderResearch/          Experiment, not part of the submission (see below)
├── backend/                    Business tools (separate CDK stack)
│   ├── lambdas/support_tools/  One handler per tool + shared validation/error handling
│   ├── lambdas/auth/           Cognito trigger that adds the customer_id claim
│   ├── cognito/user-pool.yaml  User pool and app clients (stack agentcore-workshop-prereqs)
│   ├── seed/data.json          Demo orders and customers
│   └── cdk/                    Stack: Lambdas, DynamoDB tables, least-privilege roles
├── agentcore/agentcore.json    AgentCore resources: runtime, memory, gateway, Cedar policies
├── tests/
│   ├── unit/                   Offline tests (agent input, memory config, Lambdas on moto, config consistency)
│   └── scenarios/              Live tests against the deployed system; write docs/evidence/
└── docs/
    ├── architecture.md         Diagrams
    └── evidence/               Scenario results
```

`app/OrderResearch/` is an **experiment, not part of the submitted agent**: a declarative AgentCore harness (no agent code) that calls the same Gateway with a machine (client-credentials) token. It is kept because `agentcore.json` lists it and deploying requires its folder. No requirement or test depends on it.

## Tools

| Tool | Example request | Backend |
|---|---|---|
| `get_order_status` | "Why is my order 123 delayed?" | Orders table: status, delivery estimate, delay reason; own orders only |
| `get_customer_info` | "Show my profile" | Customers table; own profile only |
| `refund_customer` | "Refund $20 for order 124, use key operation-123" | Idempotent; $1–$1,000; never above the order total; own orders only |
| `check_warranty` | "Is PROD-002 under warranty?" | Static catalog |
| `get_return_policy`, `get_product_info` | "What's the return policy for audio?" | In-process, read-only |

Demo data: customer `CUST-001` owns orders `123` (delayed), `124` (delivered), `126` (a large order, for limit tests) and `127` (cancelled, not refundable). `CUST-002` owns `125`, which `CUST-001` cannot see.

## Deploy

**Prerequisites:** Node.js 20+, Python 3.13 with [uv](https://docs.astral.sh/uv/), the AgentCore CLI, and AWS credentials for the account in `agentcore/aws-targets.json`.

```bash
# 1. Backend: Lambdas, DynamoDB tables, seed data, agent runtime role, Cognito trigger
cd backend/cdk
npm install
npm run deploy

# 2. Cognito: customer_id attribute, trigger wiring, client write restrictions
cd ../cognito
aws cloudformation deploy --stack-name agentcore-workshop-prereqs \
  --template-file user-pool.yaml --capabilities CAPABILITY_NAMED_IAM

# 3. AgentCore: runtime, memory, gateway, policies
cd ../..
agentcore deploy -y -v

# Link a login to a customer (administrator only)
aws cognito-idp admin-update-user-attributes --user-pool-id <pool-id> --username <user> \
  --user-attributes Name=custom:customer_id,Value=CUST-001
```

The order matters: the user pool invokes the trigger, the Gateway targets reference the backend's Lambda ARNs, and the runtime uses the backend's `CustomerSupportAgentRuntimeRole`. Names are fixed (`cs-*`, the role name), so the ARNs in `agentcore.json` don't change between deploys.

A schema change that adds a tool argument used by a Cedar policy needs two `agentcore deploy` runs: first the schema with the old policy, then the policy. CloudFormation can update the policy before the target, and the policy engine rejects a policy that references an argument the tool does not have yet.

Secrets for the OAuth credential provider are read from `agentcore/.env.local`, which is gitignored and never committed.

### Deploying to another account

The configuration targets one account (`682334556313`, `eu-north-1`). These identifiers are in `agentcore/aws-targets.json`, `agentcore/agentcore.json` (Cognito discovery URL and client IDs, Lambda ARNs, the runtime role ARN, the Gateway ARN in the Cedar policies), `app/OrderResearch/harness.json` and the generated `agentcore/.cli/deployed-state.json`. They are identifiers, not credentials: none of them grants access without AWS credentials for the account. To deploy elsewhere:

1. Set the account and region in `agentcore/aws-targets.json`.
2. Deploy the Cognito stack once without `LambdaConfig` (the trigger does not exist yet), and put its user pool ID and app client IDs into `agentcore.json`.
3. Deploy the backend, then the Cognito stack again with `LambdaConfig`.
4. Replace the account ID in the Lambda and role ARNs, run `agentcore deploy`, then put the new Gateway ARN into the Cedar policies and deploy again.

## Test

```bash
# Offline: agent, memory config, Lambdas (moto), gateway/policy consistency
app/CustomerSupport/.venv/Scripts/python -m pytest tests/unit      # Windows
app/CustomerSupport/.venv/bin/python -m pytest tests/unit          # macOS/Linux

# Backend infrastructure, including least-privilege IAM assertions
cd backend/cdk && npm test
```

Live scenario tests call the deployed agent and check the backend's real state in DynamoDB and Memory. The simplest way is to let them create temporary Cognito users (random passwords, linked to `CUST-001` / `CUST-002` / no customer), which are deleted when the run ends. This uses your AWS credentials; no password is needed:

```powershell
$env:CS_TEST_USERS = "1"
app/CustomerSupport/.venv/Scripts/python -m pytest tests/scenarios -s
```

Alternatively, set `CS_BEARER_TOKEN` to the access token of an existing user linked to `CUST-001`.

Each run writes its results to `docs/evidence/`.

## Try It

Sign in a user linked to a customer and invoke the agent with the access token:

```powershell
$token = aws cognito-idp initiate-auth --region eu-north-1 --auth-flow USER_PASSWORD_AUTH `
  --client-id <web-client-id> --auth-parameters USERNAME=<user>,PASSWORD=<password> `
  --query AuthenticationResult.AccessToken --output text
agentcore invoke --runtime CustomerSupport --bearer-token $token "Why is my order 123 delayed?"
```

The web client ID is in SSM (`/app/customersupport/agentcore/web_client_id`).

**Demo web chat (optional):** `app/CustomerSupport/frontend/frontend.py` is a small Flask app on port 8501 that signs in a demo user and chats with the deployed agent. It reads the user's credentials from `CS_DEMO_USERNAME` and `CS_DEMO_PASSWORD`; none are stored in code.

```powershell
$env:CS_DEMO_USERNAME = "<user>"; $env:CS_DEMO_PASSWORD = "<password>"
app/CustomerSupport/.venv/Scripts/python app/CustomerSupport/frontend/frontend.py
```
