"""Tests for providers/openrouter_provider.py — schema conversion and error mapping."""

from unittest.mock import MagicMock

import pytest

from providers.openrouter_provider import OpenRouterProvider, _map_finish_reason, _to_openai_tool


def test_to_openai_tool_conversion():
    anthropic_tool = {
        "name": "read_file",
        "description": "Read a file",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    }
    result = _to_openai_tool(anthropic_tool)
    assert result["type"] == "function"
    assert result["function"]["name"] == "read_file"
    assert "path" in result["function"]["parameters"]["properties"]


def test_map_finish_reason_stop():
    assert _map_finish_reason("stop") == "end_turn"


def test_map_finish_reason_tool_calls():
    assert _map_finish_reason("tool_calls") == "tool_use"


def test_map_finish_reason_length():
    assert _map_finish_reason("length") == "max_tokens"


def test_map_finish_reason_unknown_passthrough():
    assert _map_finish_reason("content_filter") == "error"


def test_provider_raises_token_limit_error(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    import openai

    from providers.base import ProviderTokenLimitError

    provider = OpenRouterProvider.__new__(OpenRouterProvider)

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = openai.BadRequestError(
        message="context_length_exceeded",
        response=MagicMock(status_code=400),
        body={"error": {"message": "context_length_exceeded"}},
    )
    provider._client = mock_client

    with pytest.raises(ProviderTokenLimitError):
        provider.complete(
            model="google/gemini-2.0-flash",
            system="you are helpful",
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
        )
