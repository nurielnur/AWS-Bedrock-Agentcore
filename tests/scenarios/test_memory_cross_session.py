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

import os
import time
import uuid
from datetime import datetime, timezone

import boto3
import jwt
import pytest
from agent_client import EVIDENCE_DIR, TOKEN, invoke
from agent_client import deployed_state as _deployed_state
from agent_client import region as _region

EVIDENCE_FILE = EVIDENCE_DIR / "memory_cross_session.md"
EXTRACTION_TIMEOUT_S = int(os.getenv("CS_MEMORY_TIMEOUT", "180"))
POLL_INTERVAL_S = 10

pytestmark = pytest.mark.skipif(not TOKEN, reason="set CS_BEARER_TOKEN or CS_TEST_USERS=1 (scenario tests need a deployed agent)")


def _memory_client():
    return boto3.client("bedrock-agentcore", region_name=_region())


def _records_mentioning(client, memory_id: str, namespace_path: str, text: str) -> list[dict]:
    found, token = [], None
    while True:
        kwargs = {"memoryId": memory_id, "namespacePath": namespace_path, "maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_memory_records(**kwargs)
        found += [r for r in resp.get("memoryRecordSummaries", []) if text in r.get("content", {}).get("text", "")]
        token = resp.get("nextToken")
        if not token:
            return found


def forget(actor_id: str, text: str) -> int:
    """Delete this test user's long-term records mentioning `text` (preferences, facts, summaries).

    Memory merges duplicate preferences, so with an old record present a new session A
    would produce no new record, and session B could answer from the old one. Starting
    clean makes the test prove the full store -> extract -> recall path.
    """
    client, memory_id = _memory_client(), _deployed_state()["memories"]["SharedMemory"]["memoryId"]
    records = []
    for path in (f"/users/{actor_id}/", f"/summaries/{actor_id}/"):
        records += _records_mentioning(client, memory_id, path, text)
    for i in range(0, len(records), 50):
        client.batch_delete_memory_records(memoryId=memory_id, records=[
            {"memoryRecordId": r["memoryRecordId"], "namespace": r["namespaces"][0]} for r in records[i:i + 50]])
    return len(records)


def wait_for_preference_record(actor_id: str, created_after: datetime) -> list[str]:
    """Poll Memory until a NEW long-term record (created after session A started) mentions eu-west-1.

    Records left over from earlier runs are ignored, so the test proves that this run's
    session A was extracted, not that an old record exists.
    """
    memory_id = _deployed_state()["memories"]["SharedMemory"]["memoryId"]
    client = _memory_client()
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

    deleted = forget(actor_id, "eu-west-1")
    # Deletes become visible asynchronously; wait until the user has no such records left.
    memory_id, deadline = _deployed_state()["memories"]["SharedMemory"]["memoryId"], time.monotonic() + 60
    while any(_records_mentioning(_memory_client(), memory_id, path, "eu-west-1")
              for path in (f"/users/{actor_id}/", f"/summaries/{actor_id}/")):
        assert time.monotonic() < deadline, "old eu-west-1 records were not deleted within 60s"
        time.sleep(5)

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
        f"- Clean start: deleted {deleted} earlier record(s) mentioning eu-west-1 before session A\n"
        f"- Long-term extraction took: ~{extraction_s}s (only records created after session A started count)\n\n"
        f"## Session A\n\n**User:** {prompt_a}\n\n**Agent:** {answer_a}\n\n"
        "## Long-term memory records\n\n" + "\n".join(f"- {r}" for r in records) + "\n\n"
        f"## Session B (new session)\n\n**User:** {prompt_b}\n\n**Agent:** {answer_b}\n\n"
        f"**Result:** {'PASS' if 'eu-west-1' in answer_b else 'FAIL'}\n",
        encoding="utf-8",
    )

    assert "eu-west-1" in answer_b, f"Session B did not recall the preference: {answer_b}"
    # Drift = bringing up a specific product or order from earlier conversations. Generic words
    # such as "warranty" or "refund" also appear in the agent's list of things it can help with.
    off_topic = [w for w in ("PROD-", "Smart Watch", "order 12", "#12") if w.lower() in answer_a.lower()]
    assert not off_topic, f"Session A drifted to unrelated recalled topics {off_topic}: {answer_a}"
