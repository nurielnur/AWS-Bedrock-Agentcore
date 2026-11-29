"""Consistency between agentcore.json gateway targets, tool schema files, Cedar policies and the backend.

A mismatch here (renamed tool, missing schema, policy for a tool that no longer exists)
would otherwise only show up at runtime as a denied or failing tool call.
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = json.loads((ROOT / "agentcore" / "agentcore.json").read_text())
GATEWAY = next(g for g in SPEC["agentCoreGateways"] if g["name"] == "my-gateway-secure")
POLICIES = next(p for p in SPEC["policyEngines"] if p["name"] == "CustomerSupportPolicyEngine")["policies"]
BACKEND_FUNCTIONS = {"cs-get-order-status", "cs-get-customer-info", "cs-refund-customer", "cs-check-warranty"}


def gateway_actions() -> set[str]:
    """Cedar action names the gateway exposes: '<Target>___<tool>'."""
    actions = set()
    for target in GATEWAY["targets"]:
        schema = json.loads((ROOT / target["lambdaFunctionArn"]["toolSchemaFile"]).read_text())
        actions |= {f"{target['name']}___{tool['name']}" for tool in schema}
    return actions


def policy_actions() -> dict[str, set[str]]:
    return {p["name"]: set(re.findall(r'AgentCore::Action::"([^"]+)"', p["statement"])) for p in POLICIES}


@pytest.mark.parametrize("target", GATEWAY["targets"], ids=lambda t: t["name"])
def test_every_target_has_a_valid_schema(target):
    schema_file = ROOT / target["lambdaFunctionArn"]["toolSchemaFile"]
    assert schema_file.exists()
    for tool in json.loads(schema_file.read_text()):
        assert tool["name"] and tool["description"]
        props = tool["inputSchema"]["properties"]
        assert set(tool["inputSchema"]["required"]) <= set(props)


def test_every_policy_references_an_existing_tool():
    exposed = gateway_actions()
    for name, actions in policy_actions().items():
        assert actions, f"{name} references no action"
        assert actions <= exposed, f"{name} references unknown tools {actions - exposed}"


def test_refund_policy_enforces_the_1000_limit():
    refund = next(p for p in POLICIES if "refund" in p["name"])
    assert refund["enforcementMode"] == "ACTIVE"
    assert "context.input.amount <= 1000" in refund["statement"]
    assert "context.input.amount > 0" in refund["statement"]
    assert refund["statement"].startswith("permit")
    assert GATEWAY["policyEngineConfiguration"]["mode"] == "ENFORCE"


def test_refund_schema_requires_an_idempotency_key():
    schema = json.loads((ROOT / "app/CustomerSupport/tool/refund_customer_schema.json").read_text())[0]
    assert "idempotency_key" in schema["inputSchema"]["required"]
    assert schema["inputSchema"]["properties"]["amount"]["type"] == "integer"  # Cedar compares integers


CUSTOMER_TOOLS = {"OrderStatus___get_order_status", "CustomerInfo___get_customer_info", "RefundCustomer___refund_customer"}
OWNERSHIP = 'principal.hasTag("customer_id") && context.input.customer_id == principal.getTag("customer_id")'


def test_customer_data_policies_require_the_callers_own_customer_id():
    for policy in POLICIES:
        if policy_actions()[policy["name"]] & CUSTOMER_TOOLS:
            assert OWNERSHIP in policy["statement"], policy["name"]
            assert policy["validationMode"] == "FAIL_ON_ANY_FINDINGS", policy["name"]


def test_customer_data_tools_require_a_customer_id():
    for target in GATEWAY["targets"]:
        for tool in json.loads((ROOT / target["lambdaFunctionArn"]["toolSchemaFile"]).read_text()):
            if f"{target['name']}___{tool['name']}" in CUSTOMER_TOOLS:
                assert "customer_id" in tool["inputSchema"]["required"], tool["name"]
