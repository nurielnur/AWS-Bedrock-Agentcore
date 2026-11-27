"""Unit tests for invocation input validation and user identity (no AWS calls).

The HTTP tests drive the real BedrockAgentCoreApp through Starlette's TestClient, so
they prove that validation errors reach the caller as 400/401 responses.
"""

import sys
from pathlib import Path

import jwt
import pytest
from starlette.exceptions import HTTPException
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app" / "CustomerSupport"))
import main  # noqa: E402

SESSION_ID = "test-session-0123456789-0123456789-abcd"


def make_token(**claims) -> str:
    return "Bearer " + jwt.encode(claims, "unit-test-key-not-a-secret-000000", algorithm="HS256")


# --- validate_prompt ---------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    None, "a string", ["list"],
    {}, {"prompt": None}, {"prompt": 123}, {"prompt": ["hi"]}, {"prompt": {"text": "hi"}},
    {"prompt": ""}, {"prompt": "   \n"},
    {"prompt": "x" * (main.MAX_PROMPT_CHARS + 1)},
    {"messages": [{"role": "user", "content": "hi"}]},
])
def test_invalid_payloads_are_rejected_with_400(payload):
    with pytest.raises(HTTPException) as exc:
        main.validate_prompt(payload)
    assert exc.value.status_code == 400


def test_valid_prompt_is_stripped():
    assert main.validate_prompt({"prompt": "  Why is my order 123 delayed?  "}) == "Why is my order 123 delayed?"


# --- extract_user_id ----------------------------------------------------------------

def test_user_id_is_the_sub_claim():
    assert main.extract_user_id(make_token(sub="user-123", email="a@example.com")) == "user-123"


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "Bearer not-a-jwt"])
def test_missing_or_malformed_token_is_401(header):
    with pytest.raises(HTTPException) as exc:
        main.extract_user_id(header)
    assert exc.value.status_code == 401


@pytest.mark.parametrize("claims", [{}, {"email": "a@example.com"}, {"sub": ""}, {"sub": 42}])
def test_token_without_usable_sub_is_401(claims):
    """No fallback to email: memory must be keyed by the stable subject only."""
    with pytest.raises(HTTPException) as exc:
        main.extract_user_id(make_token(**claims))
    assert exc.value.status_code == 401


# --- end to end through the runtime app ----------------------------------------------

class FakeAgent:
    def __init__(self, stop_reason="end_turn"):
        self.prompts, self.limits, self.stop_reason = [], [], stop_reason

    async def stream_async(self, prompt, limits=None):
        self.prompts.append(prompt)
        self.limits.append(limits)
        yield {"data": "Hello "}
        yield {"other": "ignored"}
        yield {"data": "there"}
        yield {"result": type("Result", (), {"stop_reason": self.stop_reason})()}


@pytest.fixture
def client(monkeypatch):
    agent = FakeAgent()
    calls = []

    def fake_get_or_create(session_id, user_id, auth_header):
        calls.append((session_id, user_id))
        return agent

    monkeypatch.setattr(main, "get_or_create_agent", fake_get_or_create)
    with TestClient(main.app) as c:
        c.agent, c.calls = agent, calls
        yield c


def post(client, body, token=None, raw=None):
    headers = {"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION_ID}
    if token:
        headers["Authorization"] = token
    if raw is not None:
        return client.post("/invocations", content=raw, headers={**headers, "Content-Type": "application/json"})
    return client.post("/invocations", json=body, headers=headers)


def test_valid_request_streams_agent_output(client):
    resp = post(client, {"prompt": "hi"}, make_token(sub="user-1"))
    assert resp.status_code == 200
    assert "Hello" in resp.text and "there" in resp.text
    assert client.calls == [(SESSION_ID, "user-1")]
    assert client.agent.prompts == ["hi"]
    assert client.agent.limits == [{"turns": main.MAX_TURNS}], "every request must be capped"
    assert main.TURN_LIMIT_MESSAGE.strip() not in resp.text


def test_turn_limit_tells_the_customer(client):
    client.agent.stop_reason = "limit_turns"
    resp = post(client, {"prompt": "hi"}, make_token(sub="user-1"))
    assert resp.status_code == 200
    assert "wasn't able to finish" in resp.text


def test_non_string_prompt_returns_400_and_agent_is_not_called(client):
    resp = post(client, {"prompt": 5}, make_token(sub="user-1"))
    assert resp.status_code == 400
    assert "string" in resp.json()["error"]
    assert client.calls == []


def test_missing_token_returns_401_and_agent_is_not_called(client):
    resp = post(client, {"prompt": "hi"})
    assert resp.status_code == 401
    assert client.calls == []


def test_token_without_sub_returns_401(client):
    resp = post(client, {"prompt": "hi"}, make_token(email="a@example.com"))
    assert resp.status_code == 401
    assert client.calls == []


def test_invalid_json_returns_400(client):
    resp = post(client, None, make_token(sub="user-1"), raw="{not json")
    assert resp.status_code == 400
