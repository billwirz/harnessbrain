"""
providers/gemini_provider.py

Google Gemini direct adapter using the google-genai SDK.
Falls back to this when Anthropic/OpenRouter are unavailable or token-limited.

Supported models: "gemini-2.0-flash", "gemini-2.0-pro", etc.
"""

import os

from providers.base import (
    LLMProvider,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTokenLimitError,
    ToolUseBlock,
)

try:
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types

    _GEMINI_AVAILABLE = True
except ImportError:
    _GEMINI_AVAILABLE = False


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(self):
        if not _GEMINI_AVAILABLE:
            raise ImportError("google-genai is not installed. Run: pip install google-genai")
        self._client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    def complete(
        self,
        model: str,
        system: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 8192,
        temperature: float = 0.2,
    ) -> ProviderResponse:
        contents = _convert_messages(messages)

        config_kwargs = {
            "system_instruction": system,
            "max_output_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            config_kwargs["tools"] = [_build_gemini_tool(tools)]
        config = types.GenerateContentConfig(**config_kwargs)

        try:
            resp = self._client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
        except genai_errors.ClientError as e:
            if getattr(e, "code", None) == 429:
                raise ProviderRateLimitError(str(e)) from e
            if self.is_token_limit_error(e):
                raise ProviderTokenLimitError(str(e)) from e
            raise

        return _parse_gemini_response(resp)


def _convert_messages(messages: list[dict]) -> list:
    """Convert OpenAI-style messages to Gemini Content objects."""
    contents = []
    for msg in messages:
        role = "user" if msg["role"] == "user" else "model"
        content = msg["content"]
        text = content if isinstance(content, str) else str(content)
        contents.append(types.Content(role=role, parts=[types.Part(text=text)]))
    return contents


def _build_gemini_tool(tools: list[dict]) -> "types.Tool":
    """Convert Anthropic-style tool schemas to a single Gemini Tool object."""
    declarations = []
    for t in tools:
        props = {
            k: types.Schema(type=types.Type.STRING)
            for k in t.get("input_schema", {}).get("properties", {})
        }
        declarations.append(
            types.FunctionDeclaration(
                name=t["name"],
                description=t.get("description", ""),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties=props,
                ),
            )
        )
    return types.Tool(function_declarations=declarations)


def _parse_gemini_response(resp) -> ProviderResponse:
    text_parts = []
    tool_calls = []

    for candidate in resp.candidates:
        for part in candidate.content.parts:
            if hasattr(part, "text") and part.text:
                text_parts.append(part.text)
            elif hasattr(part, "function_call") and part.function_call:
                fc = part.function_call
                tool_calls.append(
                    ToolUseBlock(
                        id=f"gemini_{fc.name}",
                        name=fc.name,
                        input=dict(fc.args),
                    )
                )

    stop_reason = "tool_use" if tool_calls else "end_turn"
    return ProviderResponse(
        stop_reason=stop_reason,
        text=" ".join(text_parts),
        tool_calls=tool_calls,
        raw=resp,
    )
