"""Scenario: memory works across two sessions (against the DEPLOYED agent).

Session A: the user states "My preferred AWS region is eu-west-1."
           -> wait until AgentCore Memory has extracted a long-term record for the user
Session B: a NEW session id asks for the preferred region -> answer must contain eu-west-1.

Run:
    $env:CS_BEARER_TOKEN = "<Cognito access token>"     # PowerShell
    app/CustomerSupport/.venv/Scripts/python -m pytest tests/scenarios/test_memory_cross_session.py -s

Evidence is written to docs/evidence/memory_cross_session.md.
The token is read from the environment and never written to disk.
"""

import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boto3
import jwt
import pytest

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_FILE = ROOT / "docs" / "evidence" / "memory_cross_session.md"
TOKEN = os.getenv("CS_BEARER_TOKEN")
EXTRACTION_TIMEOUT_S = int(os.getenv("CS_MEMORY_TIMEOUT", "180"))
POLL_INTERVAL_S = 10

pytestmark = pytest.mark.skipif(not TOKEN, reason="CS_BEARER_TOKEN not set (scenario tests need a deployed agent)")


def _deployed_state() -> dict:
    state = json.loads((ROOT / "agentcore" / ".cli" / "deployed-state.json").read_text())
    return state["targets"]["default"]["resources"]


def _region() -> str:
    targets = json.loads((ROOT / "agentcore" / "aws-targets.json").read_text())
    return targets[0]["region"]


def invoke(prompt: str, session_id: str) -> str:
    """Invoke the deployed agent through the AgentCore CLI and return the response text."""
    result = subprocess.run(
        ["agentcore", "invoke", "--runtime", "CustomerSupport", "--session-id", session_id,
         "--bearer-token", TOKEN, "--json", prompt],
        cwd=ROOT, capture_output=True, text=True, timeout=180, shell=os.name == "nt",
    )
    assert result.returncode == 0, f"invoke failed: {result.stderr or result.stdout}"
    try:
        body = json.loads(result.stdout)
        return body.get("response") or body.get("output") or json.dumps(body)
    except json.JSONDecodeError:
        return result.stdout


def wait_for_preference_record(actor_id: str, created_after: datetime) -> list[str]:
    """Poll Memory until a NEW long-term record (created after session A started) mentions eu-west-1.

    Records left over from earlier runs are ignored, so the test proves that this run's
    session A was extracted, not that an old record exists.
    """
    memory_id = _deployed_state()["memories"]["SharedMemory"]["memoryId"]
    client = boto3.client("bedrock-agentcore", region_name=_region())
    deadline = time.monotonic() + EXTRACTION_TIMEOUT_S
    while time.monotonic() < deadline:
        found = []
        for namespace in (f"/users/{actor_id}/preferences", f"/users/{actor_id}/facts"):
            resp = client.list_memory_records(memoryId=memory_id, namespace=namespace, maxResults=50)
            for record in resp.get("memoryRecordSummaries", []):
                text = record.get("content", {}).get("text", "")
                if "eu-west-1" in text and record["createdAt"] >= created_after:
                    found.append(f"`{namespace}`: {text}")
        if found:
            return found
        time.sleep(POLL_INTERVAL_S)
    pytest.fail(f"No long-term memory record with eu-west-1 after {EXTRACTION_TIMEOUT_S}s")


def test_preference_is_recalled_in_a_new_session():
    actor_id = jwt.decode(TOKEN, options={"verify_signature": False})["sub"]
    session_a, session_b = str(uuid.uuid4()), str(uuid.uuid4())
    assert session_a != session_b

    prompt_a = "My preferred AWS region is eu-west-1."
    session_a_started = datetime.now(timezone.utc)
    answer_a = invoke(prompt_a, session_a)

    started = time.monotonic()
    records = wait_for_preference_record(actor_id, session_a_started)
    extraction_s = round(time.monotonic() - started)

    prompt_b = "What is my preferred AWS region?"
    answer_b = invoke(prompt_b, session_b)

    EVIDENCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE_FILE.write_text(
        "# Evidence: Memory Across Two Sessions\n\n"
        f"- Run at: {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
        f"- Actor (JWT `sub`): `{actor_id}`\n"
        f"- Session A: `{session_a}`\n"
        f"- Session B: `{session_b}`\n"
        f"- Long-term extraction took: ~{extraction_s}s\n\n"
        f"## Session A\n\n**User:** {prompt_a}\n\n**Agent:** {answer_a}\n\n"
        "## Long-term memory records\n\n" + "\n".join(f"- {r}" for r in records) + "\n\n"
        f"## Session B (new session)\n\n**User:** {prompt_b}\n\n**Agent:** {answer_b}\n\n"
        f"**Result:** {'PASS' if 'eu-west-1' in answer_b else 'FAIL'}\n",
        encoding="utf-8",
    )

    assert "eu-west-1" in answer_b, f"Session B did not recall the preference: {answer_b}"
    off_topic = [w for w in ("PROD-", "Smart Watch", "warranty", "refund") if w.lower() in answer_a.lower()]
    assert not off_topic, f"Session A drifted to unrelated recalled topics {off_topic}: {answer_a}"
