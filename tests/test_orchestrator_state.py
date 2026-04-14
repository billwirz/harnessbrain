"""Tests for orchestrator/state_store.py."""

import pytest

from orchestrator.state_store import StateStore


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    state_file = tmp_path / "test_state.json"
    monkeypatch.setenv("STATE_FILE", str(state_file))
    return StateStore()


def test_set_and_get(tmp_state):
    tmp_state.set("session1", "status", "running")
    assert tmp_state.get("session1", "status") == "running"


def test_get_missing_returns_default(tmp_state):
    assert tmp_state.get("nonexistent", "key", default="fallback") == "fallback"


def test_persists_to_disk(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    monkeypatch.setenv("STATE_FILE", str(state_file))
    store = StateStore()
    store.set("sess", "foo", "bar")

    # Re-load from disk
    store2 = StateStore()
    assert store2.get("sess", "foo") == "bar"


def test_clear_session(tmp_state):
    tmp_state.set("sess1", "k", "v")
    tmp_state.set("sess2", "k", "v")
    tmp_state.clear_session("sess1")
    assert tmp_state.get("sess1", "k") is None
    assert tmp_state.get("sess2", "k") == "v"
