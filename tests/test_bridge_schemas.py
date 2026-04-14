"""Tests for bridge/schemas.py — Telegram update parsing."""

from datetime import datetime, timezone
from unittest.mock import MagicMock

from bridge.schemas import InboundMessage


def _make_telegram_update(user_id=123456789, chat_id=123456789, text="hello", ts=1700000000):
    """Build a minimal mock of a python-telegram-bot Update object."""
    update = MagicMock()
    update.message.from_user.id = user_id
    update.message.chat_id = chat_id
    update.message.text = text
    update.message.date = datetime.fromtimestamp(ts, tz=timezone.utc)
    return update


def test_parses_text_message():
    update = _make_telegram_update(text="build me a login page")
    msg = InboundMessage.from_telegram_update(update)
    assert msg.text == "build me a login page"


def test_sender_is_string_user_id():
    update = _make_telegram_update(user_id=987654321)
    msg = InboundMessage.from_telegram_update(update)
    assert msg.sender == "987654321"


def test_session_id_uses_chat_id():
    update = _make_telegram_update(chat_id=111222333)
    msg = InboundMessage.from_telegram_update(update)
    assert msg.session_id == "tg_111222333"


def test_timestamp_parsed_as_float():
    update = _make_telegram_update(ts=1700000000)
    msg = InboundMessage.from_telegram_update(update)
    assert msg.timestamp == 1700000000.0


def test_media_url_is_none():
    update = _make_telegram_update()
    msg = InboundMessage.from_telegram_update(update)
    assert msg.media_url is None


def test_empty_text_returns_empty_string():
    update = _make_telegram_update(text="")
    msg = InboundMessage.from_telegram_update(update)
    assert msg.text == ""
