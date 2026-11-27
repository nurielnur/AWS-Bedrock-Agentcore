"""Fixtures: an in-memory DynamoDB (moto) seeded with backend/seed/data.json."""

import contextlib
import json
import sys
from unittest.mock import patch

import botocore.client
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend" / "lambdas"))

from support_tools import common  # noqa: E402

SEED = json.loads((ROOT / "backend" / "seed" / "data.json").read_text(), parse_float=Decimal)


@contextlib.contextmanager
def fail_aws_operation(operation: str, error: Exception):
    """Make one AWS API operation (e.g. 'GetItem') raise `error`; all others run normally."""
    real = botocore.client.BaseClient._make_api_call

    def fake(self, operation_name, api_params):
        if operation_name == operation:
            raise error
        return real(self, operation_name, api_params)

    with patch.object(botocore.client.BaseClient, "_make_api_call", fake):
        yield


def lambda_context(tool: str = "Target___tool"):
    return SimpleNamespace(aws_request_id="req-test",
                           client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": tool}))


@pytest.fixture
def ddb(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-north-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("ORDERS_TABLE", "orders")
    monkeypatch.setenv("CUSTOMERS_TABLE", "customers")
    monkeypatch.setenv("REFUNDS_TABLE", "refunds")
    monkeypatch.setenv("MAX_REFUND_DOLLARS", "1000")
    with mock_aws():
        common.reset_clients()
        resource = boto3.resource("dynamodb", region_name="eu-north-1")
        for name, key in (("orders", "order_id"), ("customers", "customer_id"), ("refunds", "idempotency_key")):
            resource.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                                  KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                                  AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}])
        for item in SEED["orders"]:
            resource.Table("orders").put_item(Item=item)
        for item in SEED["customers"]:
            resource.Table("customers").put_item(Item=item)
        yield resource
        common.reset_clients()
