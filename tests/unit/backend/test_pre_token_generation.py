"""Cognito pre token generation trigger: the customer_id claim."""

import pytest

from auth import pre_token_generation as trigger


def event(attributes: dict) -> dict:
    return {"version": "2", "triggerSource": "TokenGeneration_Authentication",
            "request": {"userAttributes": attributes, "scopes": ["openid"]}, "response": {}}


def test_customer_id_attribute_becomes_a_claim_in_both_tokens():
    result = trigger.handler(event({"sub": "u1", "custom:customer_id": "CUST-001"}), None)
    details = result["response"]["claimsAndScopeOverrideDetails"]
    assert details["accessTokenGeneration"]["claimsToAddOrOverride"] == {"customer_id": "CUST-001"}
    assert details["idTokenGeneration"]["claimsToAddOrOverride"] == {"customer_id": "CUST-001"}


@pytest.mark.parametrize("attributes", [
    {"sub": "u1"},                                       # user not linked to a customer
    {"sub": "u1", "custom:customer_id": "CUST-1"},       # malformed
    {"sub": "u1", "custom:customer_id": "CUST-001,CUST-002"},
])
def test_no_claim_without_a_valid_customer_id(attributes):
    assert trigger.handler(event(attributes), None)["response"] == {}
