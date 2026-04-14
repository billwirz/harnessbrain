"""
tests/test_openrouter_credits.py

Unit tests for providers/openrouter_credits.py.
All HTTP calls are mocked — no real network requests.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from providers.openrouter_credits import (
    CreditInfo,
    fetch_credits,
    format_credit_summary,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_response(data: dict) -> MagicMock:
    """Build a mock urllib response that returns the given data dict as JSON."""
    body = json.dumps({"data": data}).encode("utf-8")
    mock_resp = MagicMock()
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    mock_resp.read.return_value = body
    return mock_resp


_FULL_DATA = {
    "total_credits": 20.0,
    "total_usage": 10.8737,
}

_ZERO_DATA = {
    "total_credits": 5.0,
    "total_usage": 0.0,
}


# ---------------------------------------------------------------------------
# CreditInfo properties
# ---------------------------------------------------------------------------


class TestCreditInfo:
    def test_remaining_basic(self):
        info = CreditInfo(total_credits=10.0, total_usage=3.0)
        assert info.remaining == pytest.approx(7.0)

    def test_remaining_clamps_at_zero(self):
        info = CreditInfo(total_credits=10.0, total_usage=15.0)
        assert info.remaining == 0.0

    def test_remaining_full_balance(self):
        info = CreditInfo(total_credits=20.0, total_usage=10.8737)
        assert info.remaining == pytest.approx(9.1263)

    def test_is_low_below_default_threshold(self, monkeypatch):
        monkeypatch.delenv("LOW_OPENROUTER_CREDITS_THRESHOLD", raising=False)
        info = CreditInfo(total_credits=10.0, total_usage=9.0)  # $1 left < $2 threshold
        assert info.is_low is True

    def test_is_low_above_default_threshold(self, monkeypatch):
        monkeypatch.delenv("LOW_OPENROUTER_CREDITS_THRESHOLD", raising=False)
        info = CreditInfo(total_credits=10.0, total_usage=5.0)  # $5 left > $2 threshold
        assert info.is_low is False

    def test_is_low_custom_threshold(self, monkeypatch):
        monkeypatch.setenv("LOW_OPENROUTER_CREDITS_THRESHOLD", "5.0")
        info = CreditInfo(total_credits=10.0, total_usage=8.0)  # $2 left < $5 threshold
        assert info.is_low is True

    def test_is_low_disabled_at_zero_threshold(self, monkeypatch):
        monkeypatch.setenv("LOW_OPENROUTER_CREDITS_THRESHOLD", "0")
        info = CreditInfo(total_credits=10.0, total_usage=9.99)  # $0.01 left
        assert info.is_low is False

    def test_is_low_exactly_at_threshold(self, monkeypatch):
        monkeypatch.setenv("LOW_OPENROUTER_CREDITS_THRESHOLD", "8.0")
        info = CreditInfo(total_credits=20.0, total_usage=12.0)  # exactly $8.00 left
        assert info.is_low is False  # not strictly less than

    def test_is_low_just_below_threshold(self, monkeypatch):
        monkeypatch.setenv("LOW_OPENROUTER_CREDITS_THRESHOLD", "8.0")
        info = CreditInfo(total_credits=20.0, total_usage=12.01)  # $7.99 < $8.00
        assert info.is_low is True


# ---------------------------------------------------------------------------
# fetch_credits
# ---------------------------------------------------------------------------


class TestFetchCredits:
    def test_returns_none_when_no_keys_set(self, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_MANAGEMENT_KEY", raising=False)
        assert fetch_credits() is None

    def test_returns_none_when_keys_empty(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "   ")
        monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "   ")
        assert fetch_credits() is None

    def test_uses_api_key_first(self, monkeypatch):
        """OPENROUTER_API_KEY takes priority over management key."""
        monkeypatch.setenv("OPENROUTER_API_KEY", "inference-key")
        monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "mgmt-key")
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["auth"] = req.get_header("Authorization")
            return _make_response(_FULL_DATA)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            fetch_credits()
        assert "inference-key" in captured["auth"]

    def test_falls_back_to_management_key(self, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "mgmt-key")
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["auth"] = req.get_header("Authorization")
            return _make_response(_FULL_DATA)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            fetch_credits()
        assert "mgmt-key" in captured["auth"]

    def test_parses_full_response(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        with patch("urllib.request.urlopen", return_value=_make_response(_FULL_DATA)):
            info = fetch_credits()
        assert info is not None
        assert info.total_credits == pytest.approx(20.0)
        assert info.total_usage == pytest.approx(10.8737)
        assert info.remaining == pytest.approx(9.1263)

    def test_parses_zero_usage(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        with patch("urllib.request.urlopen", return_value=_make_response(_ZERO_DATA)):
            info = fetch_credits()
        assert info is not None
        assert info.remaining == pytest.approx(5.0)
        assert info.is_low is False

    def test_returns_none_on_http_error(self, monkeypatch):
        import urllib.error

        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.HTTPError(None, 401, "Unauthorized", {}, None),
        ):
            assert fetch_credits() is None

    def test_returns_none_on_network_error(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            assert fetch_credits() is None


# ---------------------------------------------------------------------------
# format_credit_summary
# ---------------------------------------------------------------------------


class TestFormatCreditSummary:
    def test_none_returns_not_configured(self):
        assert format_credit_summary(None) == "OpenRouter credits: key not configured"

    def test_includes_usage_and_remaining(self):
        info = CreditInfo(total_credits=20.0, total_usage=10.8737)
        summary = format_credit_summary(info)
        assert "used $10.8737" in summary
        assert "remaining $9.13" in summary

    def test_includes_total(self):
        info = CreditInfo(total_credits=20.0, total_usage=5.0)
        assert "$20.00 total" in format_credit_summary(info)

    def test_low_balance_warning_appended(self, monkeypatch):
        monkeypatch.setenv("LOW_OPENROUTER_CREDITS_THRESHOLD", "5.0")
        info = CreditInfo(total_credits=10.0, total_usage=8.5)  # $1.50 < $5 threshold
        assert "LOW BALANCE" in format_credit_summary(info)

    def test_no_warning_when_balance_ok(self, monkeypatch):
        monkeypatch.delenv("LOW_OPENROUTER_CREDITS_THRESHOLD", raising=False)
        info = CreditInfo(total_credits=10.0, total_usage=1.0)  # $9 > $2 threshold
        assert "LOW BALANCE" not in format_credit_summary(info)

    def test_warning_when_exhausted(self, monkeypatch):
        monkeypatch.setenv("LOW_OPENROUTER_CREDITS_THRESHOLD", "8.0")
        info = CreditInfo(total_credits=10.0, total_usage=10.87)  # $0 remaining
        assert "LOW BALANCE" in format_credit_summary(info)
