"""
providers/mistral_provider.py

Mistral AI direct adapter using the mistralai SDK.

Supported models: "mistral-large-latest", "mistral-medium-latest",
                  "codestral-latest", "open-mistral-7b", etc.
"""

import json
import os

from providers.base import (
    LLMProvider,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTokenLimitError,
    ToolUseBlock,
)
from providers.message_adapter import anthropic_to_openai_messages

try:
    from mistralai.client.errors.httpvalidationerror import HTTPValidationError
    from mistralai.client.errors.sdkerror import SDKError
    from mistralai.client.sdk import Mistral

    _MISTRAL_AVAILABLE = True
except ImportError:
    _MISTRAL_AVAILABLE = False


class MistralProvider(LLMProvider):
    name = "mistral"

    def __init__(self):
        if not _MISTRAL_AVAILABLE:
            raise ImportError("mistralai is not installed. Run: pip install mistralai")
        self._client = Mistral(api_key=os.environ["MISTRAL_API_KEY"])

    def complete(
        self,
        model: str,
        system: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 8192,
        temperature: float = 0.2,
    ) -> ProviderResponse:
        # Mistral uses OpenAI message format — convert from Anthropic content blocks
        openai_msgs = anthropic_to_openai_messages(messages)
        mistral_messages = [{"role": "system", "content": system}] + openai_msgs
        mistral_tools = [_to_mistral_tool(t) for t in tools] if tools else None

        try:
            kwargs = {
                "model": model,
                "messages": mistral_messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            if mistral_tools:
                kwargs["tools"] = mistral_tools

            resp = self._client.chat.complete(**kwargs)

        except HTTPValidationError as e:
            # 422 from Mistral — request format problem, skip this provider
            raise ProviderRateLimitError(f"Mistral request validation error: {e}") from e
        except SDKError as e:
            if self.is_token_limit_error(e):
                raise ProviderTokenLimitError(str(e)) from e
            if "429" in str(e) or "rate" in str(e).lower():
                raise ProviderRateLimitError(str(e)) from e
            raise

        choice = resp.choices[0]
        msg = choice.message
        stop_reason = _map_finish_reason(choice.finish_reason)

        text = msg.content or ""
        tool_calls = []
        if msg.tool_calls:
            tool_calls.extend(
                ToolUseBlock(
                    id=tc.id,
                    name=tc.function.name,
                    input=json.loads(tc.function.arguments),
                )
                for tc in msg.tool_calls
            )

        return ProviderResponse(
            stop_reason=stop_reason,
            text=text,
            tool_calls=tool_calls,
            raw=resp,
        )


def _to_mistral_tool(anthropic_tool: dict) -> dict:
    return {
        "type": "function",
        "function": {
            "name": anthropic_tool["name"],
            "description": anthropic_tool.get("description", ""),
            "parameters": anthropic_tool.get("input_schema", {"type": "object", "properties": {}}),
        },
    }


def _map_finish_reason(reason) -> str:
    mapping = {
        "stop": "end_turn",
        "tool_calls": "tool_use",
        "length": "max_tokens",
    }
    return mapping.get(str(reason), str(reason))
