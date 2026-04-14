"""
providers/ollama_provider.py

Local Ollama adapter — ultimate fallback for the free escalation ladder.

Ollama exposes an OpenAI-compatible HTTP API at http://localhost:11434/v1, so
we can reuse the same openai SDK and message-conversion helpers used by
OpenRouterProvider.

Default model: mistral-nemo (12B, 128K context, native tool calling).
Override with LOCAL_MODEL_NAME env var.

Why local model as fallback?
-----------------------------
OpenRouter free-tier models have per-model AND per-day rate limits.  Once the
entire chain is rate-limited (or when the machine is offline), the only way to
continue making progress is a model that has no external quota.  A running
Ollama instance has zero marginal cost and is always available.

Setup
------
Run `python scripts/setup_local_model.py` to install Ollama and pull the model.
Check `docs/local_model.md` for detailed setup instructions.

Feature flag
-------------
Enabled when LOCAL_MODEL_ENABLED=1 (default).
Disable with LOCAL_MODEL_ENABLED=0 (e.g. in CI or resource-constrained envs).

Error handling
---------------
- Ollama not running        → ProviderCapabilityError (chain falls through)
- Model not pulled          → ProviderCapabilityError (chain falls through)
- Connection refused        → ProviderCapabilityError
- Response parsing errors   → ProviderCapabilityError
Local model never rate-limits, so ProviderRateLimitError is never raised here.
"""

import json
import logging
import os

import openai

from providers.base import (
    LLMProvider,
    ProviderCapabilityError,
    ProviderResponse,
    ProviderTokenLimitError,
    ToolUseBlock,
)
from providers.openrouter_provider import (
    _map_finish_reason,
    _to_openai_messages,
    _to_openai_tool,
)

logger = logging.getLogger(__name__)

_DEFAULT_HOST = "http://localhost:11434"
_DEFAULT_MODEL = "mistral-nemo"


class OllamaProvider(LLMProvider):
    """Local Ollama provider — no rate limits, works offline."""

    name = "local"

    def __init__(self):
        host = os.environ.get("LOCAL_MODEL_HOST", _DEFAULT_HOST).rstrip("/")
        # Ollama ignores the API key; openai SDK requires a non-empty value.
        self._client = openai.OpenAI(
            api_key="ollama",
            base_url=f"{host}/v1",
        )
        self._host = host

    # ------------------------------------------------------------------
    # LLMProvider interface
    # ------------------------------------------------------------------

    def complete(
        self,
        model: str,
        system: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 8192,
        temperature: float = 0.2,
    ) -> ProviderResponse:
        oai_messages = _to_openai_messages(system, messages)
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

        except openai.APIConnectionError as e:
            raise ProviderCapabilityError(
                f"Ollama not reachable at {self._host} — "
                f"run 'ollama serve' or 'python scripts/setup_local_model.py': {e}"
            ) from e
        except openai.NotFoundError as e:
            raise ProviderCapabilityError(
                f"Model {model!r} not found in Ollama — "
                f"run 'ollama pull {model}' to download it: {e}"
            ) from e
        except openai.BadRequestError as e:
            if self.is_token_limit_error(e):
                raise ProviderTokenLimitError(str(e)) from e
            raise ProviderCapabilityError(f"Ollama bad request for {model!r}: {e}") from e

        if not resp.choices:
            raise ProviderCapabilityError(f"Empty response from local Ollama model {model!r}")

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
                    logger.warning(
                        "Malformed tool-call JSON from local model — arguments=%r",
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

    # ------------------------------------------------------------------
    # Health check (used by setup script and tests)
    # ------------------------------------------------------------------

    def is_available(self) -> tuple[bool, str]:
        """
        Return (True, "") if Ollama is running, or (False, reason) if not.
        Does not raise — safe to call at any time.
        """
        try:
            # /api/tags lists downloaded models; fast and reliable health check.
            import urllib.request

            urllib.request.urlopen(f"{self._host}/api/tags", timeout=3)
            return True, ""
        except Exception as e:
            return False, str(e)

    def is_model_available(self, model: str) -> tuple[bool, str]:
        """
        Return (True, "") if *model* is pulled in Ollama, (False, reason) otherwise.
        """
        try:
            import json as _json
            import urllib.request

            with urllib.request.urlopen(f"{self._host}/api/tags", timeout=5) as r:
                data = _json.loads(r.read())
            names = [m.get("name", "").split(":")[0] for m in data.get("models", [])]
            if model.split(":")[0] in names:
                return True, ""
            return False, f"Model {model!r} not found. Pulled models: {names}"
        except Exception as e:
            return False, str(e)
