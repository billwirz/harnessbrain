"""
tests/test_ollama_provider.py

Unit tests for providers/ollama_provider.py.

All tests mock the openai client — no actual Ollama instance needed.
"""

from unittest.mock import MagicMock, patch

import openai
import pytest

from providers.base import (
    ProviderCapabilityError,
    ProviderResponse,
    ProviderTokenLimitError,
)
from providers.ollama_provider import OllamaProvider

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ollama_response(
    content="Hello",
    tool_calls=None,
    finish_reason="stop",
):
    """Build a minimal openai ChatCompletion mock."""
    msg = MagicMock()
    msg.content = content
    msg.tool_calls = tool_calls or []

    choice = MagicMock()
    choice.message = msg
    choice.finish_reason = finish_reason

    resp = MagicMock()
    resp.choices = [choice]
    return resp


def _make_tool_call(id="tc1", name="read_file", arguments='{"path": "a.py"}'):
    tc = MagicMock()
    tc.id = id
    tc.function.name = name
    tc.function.arguments = arguments
    return tc


# ---------------------------------------------------------------------------
# Basic completion
# ---------------------------------------------------------------------------


class TestOllamaProviderComplete:
    def _provider(self):
        with patch.dict(
            "os.environ", {"OPENROUTER_API_KEY": "x", "LOCAL_MODEL_HOST": "http://localhost:11434"}
        ):
            return OllamaProvider()

    def test_plain_text_response(self):
        provider = self._provider()
        mock_resp = _make_ollama_response(content="Done.", finish_reason="stop")
        with patch.object(provider._client.chat.completions, "create", return_value=mock_resp):
            result = provider.complete(
                model="mistral-nemo",
                system="You are helpful.",
                messages=[{"role": "user", "content": "Hello"}],
                tools=[],
            )
        assert isinstance(result, ProviderResponse)
        assert result.stop_reason == "end_turn"
        assert result.text == "Done."
        assert result.tool_calls == []

    def test_tool_call_response(self):
        provider = self._provider()
        tc = _make_tool_call(id="id1", name="run_shell", arguments='{"command": "ls"}')
        mock_resp = _make_ollama_response(
            content=None,
            tool_calls=[tc],
            finish_reason="tool_calls",
        )
        with patch.object(provider._client.chat.completions, "create", return_value=mock_resp):
            result = provider.complete(
                model="mistral-nemo",
                system="sys",
                messages=[{"role": "user", "content": "run ls"}],
                tools=[
                    {
                        "name": "run_shell",
                        "description": "run a command",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
            )
        assert result.stop_reason == "tool_use"
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0].name == "run_shell"
        assert result.tool_calls[0].input == {"command": "ls"}

    def test_malformed_tool_json_falls_back_to_empty_dict(self):
        provider = self._provider()
        tc = _make_tool_call(arguments="not valid json {{{")
        mock_resp = _make_ollama_response(tool_calls=[tc], finish_reason="tool_calls")
        with patch.object(provider._client.chat.completions, "create", return_value=mock_resp):
            result = provider.complete("mistral-nemo", "sys", [], [])
        assert result.tool_calls[0].input == {}

    def test_empty_choices_raises_capability_error(self):
        provider = self._provider()
        mock_resp = MagicMock()
        mock_resp.choices = []
        with (
            patch.object(provider._client.chat.completions, "create", return_value=mock_resp),
            pytest.raises(ProviderCapabilityError, match="Empty response"),
        ):
            provider.complete("mistral-nemo", "sys", [], [])


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


class TestOllamaProviderErrors:
    def _provider(self):
        with patch.dict("os.environ", {"LOCAL_MODEL_HOST": "http://localhost:11434"}):
            return OllamaProvider()

    def test_connection_error_raises_capability_error(self):
        provider = self._provider()
        with (
            patch.object(
                provider._client.chat.completions,
                "create",
                side_effect=openai.APIConnectionError(request=MagicMock()),
            ),
            pytest.raises(ProviderCapabilityError, match="not reachable"),
        ):
            provider.complete("mistral-nemo", "sys", [], [])

    def test_not_found_raises_capability_error(self):
        provider = self._provider()
        mock_response = MagicMock()
        mock_response.status_code = 404
        with (
            patch.object(
                provider._client.chat.completions,
                "create",
                side_effect=openai.NotFoundError(
                    message="model not found",
                    response=mock_response,
                    body={},
                ),
            ),
            pytest.raises(ProviderCapabilityError, match="not found in Ollama"),
        ):
            provider.complete("no-such-model", "sys", [], [])

    def test_token_limit_raises_token_limit_error(self):
        provider = self._provider()
        mock_response = MagicMock()
        mock_response.status_code = 400
        with (
            patch.object(
                provider._client.chat.completions,
                "create",
                side_effect=openai.BadRequestError(
                    message="context_length_exceeded",
                    response=mock_response,
                    body={},
                ),
            ),
            pytest.raises(ProviderTokenLimitError),
        ):
            provider.complete("mistral-nemo", "sys", [], [])


# ---------------------------------------------------------------------------
# Provider metadata
# ---------------------------------------------------------------------------


class TestOllamaProviderMeta:
    def test_provider_name_is_local(self):
        assert OllamaProvider.name == "local"

    def test_default_host_from_env(self):
        with patch.dict("os.environ", {"LOCAL_MODEL_HOST": "http://myserver:11434"}):
            p = OllamaProvider()
        assert p._host == "http://myserver:11434"

    def test_default_host_fallback(self):
        env = {k: v for k, v in __import__("os").environ.items() if k != "LOCAL_MODEL_HOST"}
        with patch.dict("os.environ", env, clear=True):
            p = OllamaProvider()
        assert "11434" in p._host


# ---------------------------------------------------------------------------
# LOCAL_MODEL_ENABLED filtering in models_loader
# ---------------------------------------------------------------------------


class TestLocalModelEnabledFlag:
    """Verify that models_loader respects LOCAL_MODEL_ENABLED."""

    def test_local_entry_included_when_enabled(self, monkeypatch):
        monkeypatch.setenv("MODEL_PROFILE", "free")
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "1")
        from config.models_loader import get_chain

        chain = get_chain("feature")
        assert any(e.startswith("local/") for e in chain), (
            "Expected at least one local/ entry in free chain when LOCAL_MODEL_ENABLED=1"
        )

    def test_local_entry_excluded_when_disabled(self, monkeypatch):
        monkeypatch.setenv("MODEL_PROFILE", "free")
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "0")
        from config.models_loader import get_chain

        chain = get_chain("feature")
        assert not any(e.startswith("local/") for e in chain), (
            "Expected no local/ entries in free chain when LOCAL_MODEL_ENABLED=0"
        )

    def test_paid_chain_unaffected_by_flag(self, monkeypatch):
        monkeypatch.setenv("MODEL_PROFILE", "paid")
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "1")
        from config.models_loader import get_chain

        chain = get_chain("feature")
        assert not any(e.startswith("local/") for e in chain), (
            "Paid chain should never contain local/ entries"
        )
