"""Cognito pre token generation trigger (event version V2_0): adds the `customer_id` claim.

Each Cognito user carries the custom attribute `custom:customer_id` (e.g. CUST-001), set by
an administrator. The app clients cannot write it, so a user cannot change their own ID.
This trigger copies it into the access token (which the Runtime and Gateway receive) and the
ID token as the `customer_id` claim.

The Gateway's Cedar policies read the claim as `principal.getTag("customer_id")` and only
allow order, customer and refund calls for that customer. A user without the attribute
gets no claim, and every customer-data call is then denied.
"""

import json
import logging
import re

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ATTRIBUTE = "custom:customer_id"
CLAIM = "customer_id"
CUSTOMER_ID = re.compile(r"CUST-\d{3,10}")


def handler(event: dict, context) -> dict:
    value = (event.get("request", {}).get("userAttributes") or {}).get(ATTRIBUTE)
    claims = {}
    if isinstance(value, str) and CUSTOMER_ID.fullmatch(value):
        claims[CLAIM] = value
    elif value:
        # Malformed value: issue no claim rather than an unchecked one.
        logger.warning(json.dumps({"message": "ignoring malformed customer_id attribute",
                                   "trigger": event.get("triggerSource")}))

    if claims:
        event["response"] = {"claimsAndScopeOverrideDetails": {
            "accessTokenGeneration": {"claimsToAddOrOverride": claims},
            "idTokenGeneration": {"claimsToAddOrOverride": claims},
        }}
    logger.info(json.dumps({"message": "token issued", "trigger": event.get("triggerSource"),
                            "customer_id_claim": bool(claims)}))
    return event
