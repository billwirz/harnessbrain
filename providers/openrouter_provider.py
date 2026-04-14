"""
providers/openrouter_provider.py

OpenRouter adapter. OpenRouter exposes an OpenAI-compatible API so we use
the openai SDK. OpenRouter can route to almost any model including
Gemini, Mistral, Claude, Llama, etc. via a single endpoint.

Model strings follow OpenRouter convention: "google/gemini-2.0-flash",
"mistralai/mistral-large", "anthropic/claude-sonnet-4-6", etc.

Rate-limit handling (free tier)
--------------------------------
Free-tier models have per-model rate limits (typically 20 RPM, 200 RPD).
To avoid wasting time retrying a model that won't recover within seconds:

  - On 429: set a per-model cooldown (65 s by default — just over the 60 s window).
  - `get_model_wait(model)` returns remaining cooldown seconds (0 if ready).
  - `_complete_with_retry` in agent_runner reads this before each attempt
    and sleeps asynchronously rather than polling.
  - After the entire chain is rate-limited, agent_runner retries the chain
    once; per-model cooldowns handle the wait automatically.

404 / server error handling
-----------------------------
  - 404 (model not found): mapped to ProviderCapabilityError so the chain
    falls through to the next model. Common cause: wrong model ID or the model
    was removed from OpenRouter.
  - 502/503/504 (upstream errors): same — fall through, don't crash.
"""

import json
import logging
import os
import time

import openai

logger = logging.getLogger(__name__)
from providers.base import (  # noqa: E402
    LLMProvider,
    ProviderCapabilityError,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTokenLimitError,
    ToolUseBlock,
)

# How long to put a model in cooldown after receiving a 429.
# 65 s = just past the typical 60 s rate-limit window.
_RL_COOLDOWN_SECS: int = int(os.environ.get("OPENROUTER_RL_COOLDOWN", "65"))


class OpenRouterProvider(LLMProvider):
    name = "openrouter"

    # Class-level (shared across all instances in the same process).
    # model_id -> monotonic timestamp at which it is available again.
    _model_ready_after: dict[str, float] = {}

    def __init__(self):
        self._client = openai.OpenAI(
            api_key=os.environ["OPENROUTER_API_KEY"],
            base_url="https://openrouter.ai/api/v1",
        )

    # ------------------------------------------------------------------
    # Per-model rate limit cooldown API
    # ------------------------------------------------------------------

    def get_model_wait(self, model: str) -> float:
        """
        Return seconds until *model* is available again after a 429.
        Returns 0.0 if the model is ready now.
        """
        ready_at = self._model_ready_after.get(model, 0.0)
        return max(0.0, ready_at - time.monotonic())

    def _record_rate_limit(self, model: str) -> None:
        """Set a cooldown on *model* after a 429 response."""
        until = time.monotonic() + _RL_COOLDOWN_SECS
        OpenRouterProvider._model_ready_after[model] = until
        logger.warning(
            "Model %r rate-limited — cooldown %ds (%.0f s remaining on first retry)",
            model,
            _RL_COOLDOWN_SECS,
            _RL_COOLDOWN_SECS,
        )

    @classmethod
    def clear_cooldowns(cls) -> None:
        """Reset all per-model cooldowns (used in tests)."""
        cls._model_ready_after.clear()

    def complete(
        self,
        model: str,
        system: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 8192,
        temperature: float = 0.2,
    ) -> ProviderResponse:
        # Convert Anthropic-format messages (tool_use / tool_result blocks) to
        # OpenAI format before sending to OpenRouter's OpenAI-compatible endpoint.
        oai_messages = _to_openai_messages(system, messages)

        # Convert Anthropic tool schema to OpenAI function schema
        oai_tools = [_to_openai_tool(t) for t in tools] if tools else []

        try:
            kwargs = {
                "model": model,
                "messages": oai_messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            if oai_tools:
                kwargs["tools"] = oai_tools

            resp = self._client.chat.completions.create(**kwargs)

        except openai.BadRequestError as e:
            if self.is_token_limit_error(e):
                raise ProviderTokenLimitError(str(e)) from e
            error_str = str(e)
            if "tool_use" in error_str and (
                "tool_result" in error_str or "tool_use_id" in error_str
            ):
                # Context has mismatched tool_use/tool_result blocks — treat as capability
                # error so the caller can repair context and fall through to next model.
                raise ProviderCapabilityError(f"Malformed tool context: {e}") from e
            raise
        except openai.PermissionDeniedError as e:
            # 403: key limit exceeded or account suspended — treat as rate limit so
            # the caller waits/retries or surfaces a clear error to the user.
            error_str = str(e)
            if "Key limit exceeded" in error_str or "limit" in error_str.lower():
                raise ProviderRateLimitError(
                    f"OpenRouter key limit reached — manage at openrouter.ai/settings/keys: {e}"
                ) from e
            raise
        except openai.NotFoundError as e:
            raise ProviderCapabilityError(
                f"Model {model!r} not found on OpenRouter — check model ID: {e}"
            ) from e
        except openai.RateLimitError as e:
            # Must come BEFORE APIStatusError — RateLimitError is a subclass of
            # APIStatusError, so ordering matters. 429 → ProviderRateLimitError.
            self._record_rate_limit(model)
            raise ProviderRateLimitError(str(e)) from e
        except openai.APIStatusError as e:
            if e.status_code in (502, 503, 504):
                raise ProviderCapabilityError(
                    f"OpenRouter upstream error {e.status_code} for {model!r}: {e}"
                ) from e
            raise

        if not resp.choices:
            # OpenRouter occasionally returns an empty or null choices list (e.g.
            # provider-side errors surfaced as 200 OK with no choices).  Treat it
            # as a capability error so the caller falls through to the next model.
            # NOTE: do NOT use a local import here — it shadows the module-level import
            # and causes UnboundLocalError in the earlier except handlers (Python scoping).
            error_info = getattr(resp, "error", None) or {}
            raise ProviderCapabilityError(f"Empty choices in response from {model}: {error_info}")
        choice = resp.choices[0]
        msg = choice.message
        stop_reason = _map_finish_reason(choice.finish_reason)

        text = msg.content or ""
        tool_calls = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                try:
                    tool_input = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    # Some models (e.g. GLM) occasionally emit malformed JSON in
                    # tool arguments.  Fall back to an empty dict so the agentic
                    # loop can continue; the tool will receive {} and likely
                    # return an error, which the model can recover from.
                    logger.warning(
                        "Malformed tool-call JSON from model — arguments=%r",
                        tc.function.arguments,
                    )
                    tool_input = {}
                tool_calls.append(
                    ToolUseBlock(
                        id=tc.id,
                        name=tc.function.name,
                        input=tool_input,
                    )
                )

        return ProviderResponse(
            stop_reason=stop_reason,
            text=text,
            tool_calls=tool_calls,
            raw=resp,
        )


def _to_openai_messages(system: str, messages: list) -> list:
    """
    Convert an Anthropic-format message list to OpenAI format.

    Anthropic stores:
      - Assistant tool calls as content blocks: [{"type":"tool_use","id":...}]
      - Tool results as user messages:          [{"type":"tool_result","tool_use_id":...}]

    OpenAI expects:
      - Assistant tool calls as:  {"role":"assistant","tool_calls":[{"id":...,"function":{...}}]}
      - Tool results as:          {"role":"tool","tool_call_id":...,"content":"..."}
    """
    result = [{"role": "system", "content": system}]

    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        if isinstance(content, str):
            result.append({"role": role, "content": content})
            continue

        if not isinstance(content, list):
            result.append({"role": role, "content": str(content)})
            continue

        # Separate block types
        text_blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "text"]
        tool_use = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        tool_results = [
            b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
        ]

        if tool_results:
            # Each tool result becomes a separate "tool" role message
            result.extend(
                {
                    "role": "tool",
                    "tool_call_id": tr.get("tool_use_id", ""),
                    "content": tr.get("content", ""),
                }
                for tr in tool_results
            )

        elif tool_use and role == "assistant":
            # Assistant turn that called tools
            oai_calls = [
                {
                    "id": tu["id"],
                    "type": "function",
                    "function": {
                        "name": tu["name"],
                        "arguments": json.dumps(tu.get("input", {})),
                    },
                }
                for tu in tool_use
            ]
            text = " ".join(b["text"] for b in text_blocks) or None
            result.append(
                {
                    "role": "assistant",
                    "content": text,
                    "tool_calls": oai_calls,
                }
            )

        else:
            # Plain list content (e.g. loop-detection text blocks injected by agent_runner)
            text = " ".join(b.get("text", "") for b in text_blocks)
            result.append({"role": role, "content": text})

    return result


def _to_openai_tool(anthropic_tool: dict) -> dict:
    return {
        "type": "function",
        "function": {
            "name": anthropic_tool["name"],
            "description": anthropic_tool.get("description", ""),
            "parameters": anthropic_tool.get("input_schema", {"type": "object", "properties": {}}),
        },
    }


def _map_finish_reason(reason: str) -> str:
    return {
        "stop": "end_turn",
        "tool_calls": "tool_use",
        "length": "max_tokens",
        "content_filter": "error",
    }.get(reason, reason)
