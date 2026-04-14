"""
providers/__init__.py

Registry of all LLM providers. Resolves provider by name and manages
the fallback chain when a model hits token/rate limits.

Active providers (all agents route through these):
  openrouter  — single gateway to all models; usage visible in credit dashboard
  local       — local Ollama instance (ultimate fallback, no rate limits, works offline)
                enabled when LOCAL_MODEL_ENABLED=1 (default); disable with =0

Experimental (registered but not used in any active agent chain):
  mistral     — direct Mistral API; kept for future use (needs MISTRAL_API_KEY)
  gemini      — direct Gemini API; kept for future use (needs GEMINI_API_KEY)

Local model setup: python scripts/setup_local_model.py
"""

from providers.base import ProviderRateLimitError
from providers.gemini_provider import GeminiProvider
from providers.mistral_provider import MistralProvider
from providers.ollama_provider import OllamaProvider
from providers.openrouter_provider import OpenRouterProvider

_REGISTRY = {
    "openrouter": OpenRouterProvider,
    "local": OllamaProvider,  # local Ollama fallback
    # Experimental — not used in any active agent fallback_chain
    "gemini": GeminiProvider,
    "mistral": MistralProvider,
}


def get_provider(name: str):
    cls = _REGISTRY.get(name)
    if not cls:
        raise ValueError(f"Unknown provider: {name!r}. Available: {list(_REGISTRY)}")
    try:
        return cls()
    except ImportError as e:
        # SDK not installed — treat as unavailable so fallback chain continues
        raise ProviderRateLimitError(f"Provider {name!r} SDK not installed: {e}") from e
