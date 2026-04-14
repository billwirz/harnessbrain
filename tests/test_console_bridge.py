"""
Tests for bridge/mock_telegram.py

Covers:
- MockTelegramClient records messages and prints them
- Long messages are stored as a single entry (no splitting — mock doesn't enforce Telegram limits)
- Router._make_notifier() uses the injected client when provided
- Router falls back to real TelegramClient when no client is injected (import-level check only)
"""

from unittest.mock import MagicMock

import pytest

from bridge.mock_telegram import MOCK_SENDER, MOCK_SESSION
from bridge.router import Router
from bridge.schemas import InboundMessage

# ---------------------------------------------------------------------------
# MockTelegramClient
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mock_client_records_message(mock_telegram_client):
    await mock_telegram_client.send_message("hello world")
    assert len(mock_telegram_client.sent_messages) == 1
    assert mock_telegram_client.sent_messages[0]["text"] == "hello world"
    assert mock_telegram_client.sent_messages[0]["to"] is None
    assert mock_telegram_client.sent_messages[0]["media_path"] is None


@pytest.mark.asyncio
async def test_mock_client_records_recipient(mock_telegram_client):
    await mock_telegram_client.send_message("hi", to="999")
    assert mock_telegram_client.sent_messages[0]["to"] == "999"


@pytest.mark.asyncio
async def test_mock_client_records_media_path(mock_telegram_client):
    await mock_telegram_client.send_message("photo caption", media_path="/tmp/shot.png")
    assert mock_telegram_client.sent_messages[0]["media_path"] == "/tmp/shot.png"


@pytest.mark.asyncio
async def test_mock_client_accumulates_multiple_messages(mock_telegram_client):
    for i in range(5):
        await mock_telegram_client.send_message(f"msg {i}")
    assert len(mock_telegram_client.sent_messages) == 5


@pytest.mark.asyncio
async def test_mock_client_stores_very_long_message(mock_telegram_client):
    long_text = "x" * 10_000
    await mock_telegram_client.send_message(long_text)
    # Mock doesn't split — stores the full text as one entry
    assert mock_telegram_client.sent_messages[0]["text"] == long_text


# ---------------------------------------------------------------------------
# Router client injection
# ---------------------------------------------------------------------------


def _make_router(client):
    """Build a Router with a mock runner/planner and an injected client."""
    mock_runner = MagicMock()
    mock_runner.gate = MagicMock()
    mock_planner = MagicMock()
    return Router(runner=mock_runner, planner=mock_planner, telegram_client=client)


@pytest.mark.asyncio
async def test_router_notifier_uses_injected_client(mock_telegram_client):
    router = _make_router(mock_telegram_client)
    notify = router._make_notifier("sender_123")
    await notify("task done")
    assert len(mock_telegram_client.sent_messages) == 1
    assert mock_telegram_client.sent_messages[0]["text"] == "task done"
    assert mock_telegram_client.sent_messages[0]["to"] == "sender_123"


@pytest.mark.asyncio
async def test_router_notifier_passes_media_path(mock_telegram_client):
    router = _make_router(mock_telegram_client)
    notify = router._make_notifier("sender_123")
    await notify("screenshot attached", media_path="/tmp/shot.png")
    assert mock_telegram_client.sent_messages[0]["media_path"] == "/tmp/shot.png"


@pytest.mark.asyncio
async def test_router_multiple_notifiers_share_client(mock_telegram_client):
    """Multiple notifiers built from the same router should all hit the same client."""
    router = _make_router(mock_telegram_client)
    notify_a = router._make_notifier("user_a")
    notify_b = router._make_notifier("user_b")
    await notify_a("from a")
    await notify_b("from b")
    assert len(mock_telegram_client.sent_messages) == 2
    assert mock_telegram_client.sent_messages[0]["to"] == "user_a"
    assert mock_telegram_client.sent_messages[1]["to"] == "user_b"


def test_router_no_injected_client_uses_lazy_real_client(monkeypatch):
    """When no client is injected, _make_notifier creates a TelegramClient lazily.
    We just verify it tries to import and instantiate TelegramClient — we don't
    actually call it (that would require credentials)."""
    instantiated = []

    class FakeTelegramClient:
        def __init__(self):
            instantiated.append(self)

        async def send_message(self, *a, **kw):
            pass

    import bridge.router as router_module

    monkeypatch.setattr(router_module, "TelegramClient", FakeTelegramClient)

    mock_runner = MagicMock()
    mock_planner = MagicMock()
    router = Router(runner=mock_runner, planner=mock_planner)  # no telegram_client
    router._make_notifier("someone")
    assert len(instantiated) == 1


# ---------------------------------------------------------------------------
# InboundMessage construction (console mode sanity check)
# ---------------------------------------------------------------------------


def test_inbound_message_console_fields():
    msg = InboundMessage(
        sender=MOCK_SENDER,
        text="write a login page",
        session_id=MOCK_SESSION,
        timestamp=1_700_000_000.0,
    )
    assert msg.sender == MOCK_SENDER
    assert msg.session_id == MOCK_SESSION
    assert msg.text == "write a login page"
