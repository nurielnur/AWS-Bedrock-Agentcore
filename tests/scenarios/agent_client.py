"""Helpers for scenario tests against the DEPLOYED agent and backend.

Requires CS_BEARER_TOKEN (a Cognito access token) in the environment. The token is
passed to the AgentCore CLI and never written to disk.
"""

import json
import os
import subprocess
import uuid
from functools import cache
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = ROOT / "docs" / "evidence"
TOKEN = os.getenv("CS_BEARER_TOKEN")


@cache
def deployed_state() -> dict:
    state = json.loads((ROOT / "agentcore" / ".cli" / "deployed-state.json").read_text())
    return state["targets"]["default"]["resources"]


@cache
def region() -> str:
    return json.loads((ROOT / "agentcore" / "aws-targets.json").read_text())[0]["region"]


@cache
def backend_outputs() -> dict[str, str]:
    stack = boto3.client("cloudformation", region_name=region()).describe_stacks(
        StackName="CustomerSupportBackend")["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}


def table(output_key: str):
    return boto3.resource("dynamodb", region_name=region()).Table(backend_outputs()[output_key])


def new_session_id() -> str:
    return str(uuid.uuid4())


def invoke(prompt: str, session_id: str) -> str:
    """Invoke the deployed agent through the AgentCore CLI and return the response text."""
    result = subprocess.run(
        ["agentcore", "invoke", "--runtime", "CustomerSupport", "--session-id", session_id,
         "--bearer-token", TOKEN, "--json", prompt],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180, shell=os.name == "nt",
    )
    assert result.returncode == 0, f"invoke failed: {result.stderr or result.stdout}"
    try:
        body = json.loads(result.stdout)
        return body.get("response") or body.get("output") or json.dumps(body)
    except json.JSONDecodeError:
        return result.stdout
