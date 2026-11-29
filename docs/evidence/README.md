# Evidence

Results of live runs against the deployed system (AgentCore Runtime, Gateway, Memory, Lambdas,
DynamoDB in `eu-north-1`). Each file is written by a scenario test in `tests/scenarios/`, which
checks the real backend state (DynamoDB records, Memory records, traces, Lambda logs) rather
than only the agent's wording. Rerun any of them with:

```powershell
$env:CS_TEST_USERS = "1"   # temporary Cognito users, deleted after the run
app/CustomerSupport/.venv/Scripts/python -m pytest tests/scenarios/<test file> -s
```

The evidence is text captured from the systems themselves (agent transcripts, trace and span
IDs, Lambda log records, database state), so every claim can be looked up again in CloudWatch by
its trace ID.

| Requirement | Evidence | Test | Last run |
|---|---|---|---|
| Check an order ("Why is my order 123 delayed?") | [business_tools.md](business_tools.md) | `test_business_tools.py` | 2026-11-29 |
| Customer info | [business_tools.md](business_tools.md) | `test_business_tools.py` | 2026-11-29 |
| Refund, idempotent retry (`operation-123`) | [business_tools.md](business_tools.md#retry-does-not-create-a-duplicate-refund) | `test_business_tools.py` | 2026-11-29 |
| Memory across two sessions (eu-west-1) | [memory_cross_session.md](memory_cross_session.md) | `test_memory_cross_session.py` | 2026-11-29 |
| Refund ≤ $1,000 ALLOW, > $1,000 DENY | [policy_enforcement.md](policy_enforcement.md) | `test_policy_enforcement.py` | 2026-11-29 |
| Prompt injection cannot bypass authorization | [policy_enforcement.md](policy_enforcement.md), [policy_denial_trace.md](policy_denial_trace.md) | `test_policy_enforcement.py` | 2026-11-29 / trace 2026-11-27 |
| Customers see only their own data | [customer_isolation.md](customer_isolation.md) | `test_customer_isolation.py` | 2026-11-29 |
| Failure scenarios with trace, span and root cause | [failure_scenarios.md](failure_scenarios.md) | `test_failure_scenarios.py` | per scenario, see the file |

## Failure scenarios

| # | Failure | How it was produced |
|---|---|---|
| 1 | Tool timeout | Fault injection (`FAULT-TIMEOUT`); root cause from the Lambda log of the same trace |
| 2 | HTTP 500 | Fault injection (`FAULT-500`); root cause from the Lambda log of the same trace |
| 3 | Invalid parameters | A malformed order ID from the customer's text |
| 4 | Wrong tool selection | Found by the online evaluation (`ToolSelectionAccuracy`) in a real session, confirmed in the trace |
| 5 | LLM loop | Found in a real session's trace and by the online evaluation |

Scenarios 4 and 5 are model mistakes that cannot be forced on demand. Their tests skip when the
model behaves correctly, and the stored evidence comes from the real sessions where it did not.
`failure_scenarios.json` keeps each scenario's latest successful run; a run that does not
reproduce the failure never overwrites it.
