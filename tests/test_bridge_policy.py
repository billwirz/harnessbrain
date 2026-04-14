"""Tests for bridge/policy.py — allowlist and rate limiting."""

from bridge.policy import PolicyEngine
from bridge.schemas import InboundMessage


def _make_msg(sender="123456789", text="hello"):
    return InboundMessage(sender=sender, text=text, session_id=f"tg_{sender}", timestamp=1.0)


def test_allows_message_when_no_allowlist_configured(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "")
    engine = PolicyEngine()
    assert engine.is_allowed(_make_msg()) is True


def test_blocks_message_from_unknown_sender(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "123456789")
    import importlib

    import bridge.policy

    importlib.reload(bridge.policy)
    from bridge.policy import PolicyEngine as PE

    engine = PE()
    assert engine.is_allowed(_make_msg(sender="999999999")) is False


def test_allows_message_from_allowlisted_sender(monkeypatch):
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "123456789")
    import importlib

    import bridge.policy

    importlib.reload(bridge.policy)
    from bridge.policy import PolicyEngine as PE

    engine = PE()
    assert engine.is_allowed(_make_msg(sender="123456789")) is True


def test_rate_limit_blocks_after_max_messages():
    engine = PolicyEngine(rate_limit=3, window_seconds=3600)
    msg = _make_msg()
    assert engine.is_allowed(msg) is True
    assert engine.is_allowed(msg) is True
    assert engine.is_allowed(msg) is True
    assert engine.is_allowed(msg) is False  # 4th message blocked


def test_phase_defaults_to_1(monkeypatch):
    monkeypatch.delenv("PHASE", raising=False)
    engine = PolicyEngine()
    assert engine.current_phase() == 1


def test_phase_reads_from_env(monkeypatch):
    monkeypatch.setenv("PHASE", "2")
    engine = PolicyEngine()
    assert engine.current_phase() == 2
