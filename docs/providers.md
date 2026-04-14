# Providers & Model Fallback

## How the fallback chain works

Every agent has a `fallback_chain` in `config/agents.yaml` — an ordered list of `"provider/model"` strings. The agent runner tries them in order:

1. Call `provider.complete()` with the current model
2. If it succeeds → continue the agentic loop
3. If it raises `ProviderTokenLimitError` or `ProviderRateLimitError` → trim context to last 3 messages, try next in chain
4. If all providers exhausted → return `status: all_providers_exhausted` and notify via Telegram

This means agents degrade gracefully under load or when a model is unavailable, rather than failing hard.

---

## Current fallback chains (`config/agents.yaml`)

All active agents route through **OpenRouter only** so every call is visible in the
credit dashboard (see `OPENROUTER_MANAGEMENT_KEY` in [setup.md](setup.md)).

### feature agent
```
openrouter/qwen/qwen3.6-plus             ← primary; capable and cheap
openrouter/z-ai/glm-5.1                 ← stronger fallback
openrouter/anthropic/claude-sonnet-4-6  ← last resort
```

### test agent
```
openrouter/qwen/qwen3.6-plus
openrouter/z-ai/glm-5.1
openrouter/anthropic/claude-sonnet-4-6
```

### review agent
```
openrouter/qwen/qwen3.6-plus
openrouter/z-ai/glm-5.1
openrouter/anthropic/claude-sonnet-4-6
```

### devops agent (Phase 2+)
```
openrouter/qwen/qwen3.6-plus
openrouter/z-ai/glm-5.1
openrouter/anthropic/claude-sonnet-4-6
```

### task planner (internal, not an agent)
```
openrouter/qwen/qwen3.6-plus
openrouter/anthropic/claude-sonnet-4-6
```

---

## Provider reference

### OpenRouter (`openrouter_provider.py`) — active
- **Auth:** `OPENROUTER_API_KEY`
- **Credit monitoring:** `OPENROUTER_MANAGEMENT_KEY` (separate key; see [setup.md](setup.md))
- **SDK:** `openai` Python SDK pointed at `https://openrouter.ai/api/v1`
- **Models:** Any model on openrouter.ai — use their full model string, e.g.
  `qwen/qwen3.6-plus`, `z-ai/glm-5.1`, `anthropic/claude-sonnet-4-6`
- **Tool use:** OpenAI function-calling format (converted automatically from Anthropic schema)
- **Errors:** `openai.BadRequestError`, `openai.RateLimitError`
- **Free models:** Many models are available at `$0` on OpenRouter — append `:free` to the model string

### Mistral (`mistral_provider.py`) — experimental
- **Status:** Registered in the provider registry but not used in any active agent chain.
  Available for experimentation. Will be assigned a role when a suitable use case is identified.
- **Auth:** `MISTRAL_API_KEY`
- **SDK:** `mistralai`
- **Models:** `mistral-large-latest`, `mistral-medium-latest`, `codestral-latest`, `open-mistral-7b`
- **Tool use:** OpenAI-compatible function-calling (same format as OpenRouter)
- **Errors:** `mistralai.models.SDKError`
- **Note:** Install with `pip install mistralai`

### Gemini (`gemini_provider.py`) — experimental
- **Status:** Registered but not used in any active agent chain.
- **Auth:** `GEMINI_API_KEY`
- **SDK:** `google-generativeai`
- **Models:** `gemini-2.0-flash`, `gemini-2.0-pro`
- **Tool use:** Gemini `FunctionDeclaration` format (converted automatically)
- **Note:** Install with `pip install google-generativeai`

---

## Customising the fallback chain

Edit `config/agents.yaml`. The format is:

```yaml
fallback_chain:
  - provider_name/model_string
  - provider_name/model_string
```

Where `provider_name` is one of: `openrouter`, `gemini` (experimental), `mistral` (experimental).

**Example:** Add a free-tier step between qwen and claude to save cost:

```yaml
feature:
  fallback_chain:
    - openrouter/z-ai/glm-5.1
    - openrouter/qwen/qwen3.6-plus:free
    - openrouter/anthropic/claude-sonnet-4-6
```

**Finding OpenRouter model strings:** Browse at `openrouter.ai/models`. Free models are marked with `:free`.

---

## Adding a new provider

1. Create `providers/your_provider.py` implementing `LLMProvider`:

```python
from providers.base import LLMProvider, ProviderResponse, ProviderTokenLimitError

class YourProvider(LLMProvider):
    name = "yourprovider"

    def complete(self, model, system, messages, tools, max_tokens, temperature) -> ProviderResponse:
        # Call your provider's API
        # Return a normalised ProviderResponse
        # Raise ProviderTokenLimitError on context exceeded
```

2. Register it in `providers/__init__.py`:

```python
from providers.your_provider import YourProvider
_REGISTRY["yourprovider"] = YourProvider
```

3. Add it to any agent's `fallback_chain` in `config/agents.yaml`:

```yaml
fallback_chain:
  - openrouter/qwen/qwen3.6-plus
  - yourprovider/your-model-name
```

No changes to `agent_runner.py` are needed.

---

## Cost monitoring

All active inference goes through OpenRouter. Credit usage is tracked via:

- **Startup:** balance logged when `python3 orchestrator/main.py serve` starts
- **Post-session:** balance logged after each completed task list
- **Low-balance warning:** Telegram notification when remaining balance drops below
  `LOW_OPENROUTER_CREDITS_THRESHOLD` (default: $2.00)
- **CLI:** `python3 orchestrator/main.py credits` prints current balance

See `providers/openrouter_credits.py` for implementation details.
