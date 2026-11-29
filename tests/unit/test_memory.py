"""Unit tests for memory wiring and the per-session agent cache (no AWS calls)."""

import importlib
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[2] / "app" / "CustomerSupport"
sys.path.insert(0, str(APP_DIR))


@pytest.fixture
def session_module(monkeypatch):
    monkeypatch.setenv("MEMORY_SHAREDMEMORY_ID", "mem-test")
    monkeypatch.setenv("AWS_REGION", "eu-north-1")
    import memory.session as session

    return importlib.reload(session)


@pytest.fixture
def main_module(monkeypatch):
    import main

    main._agents.clear()
    built = []

    class FakeAgent:
        def __init__(self, session_id, user_id, auth):
            self.session_id, self.user_id, self.auth = session_id, user_id, auth
            self.cleaned = False

        def cleanup(self):
            self.cleaned = True

    def fake_build(session_id, user_id, auth_header):
        agent = FakeAgent(session_id, user_id, auth_header)
        built.append(agent)
        return agent

    monkeypatch.setattr(main, "_build_agent", fake_build)
    main.built = built
    yield main
    main._agents.clear()


# --- memory/session.py -------------------------------------------------------

def test_every_namespace_is_keyed_by_user(session_module):
    for namespace in session_module.RETRIEVAL_CONFIG:
        assert "{actorId}" in namespace


def test_preferences_are_recalled_across_sessions(session_module):
    prefs = [ns for ns in session_module.RETRIEVAL_CONFIG if "preferences" in ns]
    assert prefs and all("{sessionId}" not in ns for ns in prefs)


def test_summaries_are_limited_to_the_current_session(session_module):
    """Past sessions' summaries describe stale tool results; injecting them made the agent
    answer order questions from memory instead of calling the tool."""
    summaries = [ns for ns in session_module.RETRIEVAL_CONFIG if ns.startswith("/summaries/")]
    assert summaries == ["/summaries/{actorId}/{sessionId}"]


def test_preferences_namespace_is_retrieved(session_module):
    assert "/users/{actorId}/preferences" in session_module.RETRIEVAL_CONFIG


def test_retrieval_thresholds_filter_unrelated_records(session_module):
    """Measured: unrelated records score up to ~0.44, relevant ones ~0.5-0.6."""
    for namespace, cfg in session_module.RETRIEVAL_CONFIG.items():
        assert cfg.relevance_score >= 0.5, namespace


def test_semantic_facts_are_not_auto_injected(session_module):
    """Facts score ~0.33 regardless of the query, so they cannot be filtered by relevance."""
    assert not any("/facts" in ns for ns in session_module.RETRIEVAL_CONFIG)


def test_namespaces_match_agentcore_json_strategies(session_module):
    import json

    spec = json.loads((APP_DIR.parents[1] / "agentcore" / "agentcore.json").read_text())
    memory = next(m for m in spec["memories"] if m["name"] == "SharedMemory")
    templates = [t for s in memory["strategies"] for t in s.get("namespaceTemplates", [])]
    types = {s["type"] for s in memory["strategies"]}

    assert "USER_PREFERENCE" in types
    for namespace in session_module.RETRIEVAL_CONFIG:
        assert any(t.startswith(namespace) for t in templates), f"{namespace} has no matching strategy"


def test_missing_memory_id_warns_and_returns_none(monkeypatch, caplog):
    monkeypatch.delenv("MEMORY_SHAREDMEMORY_ID", raising=False)
    import memory.session as session

    session = importlib.reload(session)
    with caplog.at_level("WARNING"):
        assert session.get_memory_session_manager("s" * 36, "user-1") is None
    assert "WITHOUT memory" in caplog.text


# --- main.py agent cache -------------------------------------------------------

def test_same_session_and_token_reuses_agent(main_module):
    a = main_module.get_or_create_agent("session-A", "user-1", "Bearer t1")
    b = main_module.get_or_create_agent("session-A", "user-1", "Bearer t1")
    assert a is b
    assert len(main_module.built) == 1


def test_different_sessions_get_different_agents(main_module):
    a = main_module.get_or_create_agent("session-A", "user-1", "Bearer t1")
    b = main_module.get_or_create_agent("session-B", "user-1", "Bearer t1")
    assert a is not b
    assert (b.session_id, b.user_id) == ("session-B", "user-1")


def test_different_users_never_share_an_agent(main_module):
    a = main_module.get_or_create_agent("session-A", "user-1", "Bearer t1")
    b = main_module.get_or_create_agent("session-A", "user-2", "Bearer t2")
    assert a is not b
    assert b.user_id == "user-2"


def test_refreshed_token_rebuilds_agent_and_cleans_up_old_one(main_module):
    old = main_module.get_or_create_agent("session-A", "user-1", "Bearer old")
    new = main_module.get_or_create_agent("session-A", "user-1", "Bearer new")
    assert new is not old
    assert new.auth == "Bearer new"
    assert old.cleaned


def test_cache_is_bounded(main_module, monkeypatch):
    monkeypatch.setattr(main_module, "MAX_CACHED_AGENTS", 2)
    first = main_module.get_or_create_agent("s1", "u", "Bearer t")
    main_module.get_or_create_agent("s2", "u", "Bearer t")
    main_module.get_or_create_agent("s3", "u", "Bearer t")
    assert len(main_module._agents) == 2
    assert first.cleaned


# --- main.py customer identity --------------------------------------------------------

def _token(claims: dict) -> str:
    import jwt
    return "Bearer " + jwt.encode(claims, "k" * 32, algorithm="HS256")


def test_customer_id_is_read_from_the_token(main_module):
    assert main_module.extract_customer_id(_token({"sub": "u", "customer_id": "CUST-001"})) == "CUST-001"


@pytest.mark.parametrize("header", [None, "", "Bearer not-a-jwt", "Bearer"])
def test_missing_or_malformed_token_has_no_customer(main_module, header):
    assert main_module.extract_customer_id(header) is None


def test_invalid_customer_claim_is_ignored(main_module):
    assert main_module.extract_customer_id(_token({"sub": "u", "customer_id": "CUST-002 or anyone"})) is None


def test_system_prompt_names_the_signed_in_customer(main_module):
    assert 'customer_id="CUST-001"' in main_module.system_prompt("CUST-001")
    assert "not linked to a customer account" in main_module.system_prompt(None)
