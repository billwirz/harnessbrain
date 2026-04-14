"""
tests/test_provider_registry.py

Tests that the provider registry reflects the all-OpenRouter + local-fallback architecture:
  - anthropic is NOT registered (direct Anthropic SDK removed)
  - openrouter is the primary active provider
  - local (Ollama) is registered as the offline fallback
  - mistral and gemini are registered (experimental) but absent from all agent chains
  - task planner uses only openrouter/local entries
  - model chains (via models_loader) contain only openrouter/local entries

Chain assertions for the free profile require LOCAL_MODEL_ENABLED=1 (the default).
Chain assertions for the paid profile use monkeypatch to set MODEL_PROFILE=paid.
"""

import pytest

from config.models_loader import get_chain, get_chain_tuples
from providers import _REGISTRY, get_provider

# Providers that are allowed in active agent chains.
_APPROVED_PROVIDERS = {"openrouter", "local"}


# ---------------------------------------------------------------------------
# Registry contents
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_anthropic_not_registered(self):
        assert "anthropic" not in _REGISTRY

    def test_openrouter_registered(self):
        assert "openrouter" in _REGISTRY

    def test_local_registered(self):
        """Local Ollama provider must be registered as the offline fallback."""
        assert "local" in _REGISTRY

    def test_mistral_registered_as_experimental(self):
        """Mistral stays in registry for future use but is not in active chains."""
        assert "mistral" in _REGISTRY

    def test_gemini_registered_as_experimental(self):
        assert "gemini" in _REGISTRY

    def test_get_provider_raises_for_anthropic(self):
        with pytest.raises(ValueError, match="Unknown provider"):
            get_provider("anthropic")

    def test_get_provider_raises_for_unknown(self):
        with pytest.raises(ValueError, match="Unknown provider"):
            get_provider("nonexistent_provider")

    def test_anthropic_provider_module_absent(self):
        """The anthropic_provider.py file should not exist in the providers package."""
        import importlib
        import importlib.util

        spec = importlib.util.find_spec("providers.anthropic_provider")
        assert spec is None, (
            "providers/anthropic_provider.py should have been deleted — "
            "all Claude access goes through OpenRouter"
        )


# ---------------------------------------------------------------------------
# Model chains — all active chains must use approved providers only.
# "openrouter" and "local" are the two approved providers.
# Paid profile: openrouter only (3 entries).
# Free profile: openrouter + optional local fallback.
# ---------------------------------------------------------------------------


class TestAgentChains:
    def _chain(self, agent_name):
        return get_chain(agent_name)

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_all_entries_use_approved_providers(self, agent, monkeypatch):
        """Every chain entry must use 'openrouter/' or 'local/' — no direct SDK providers."""
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "1")
        chain = self._chain(agent)
        for entry in chain:
            provider = entry.split("/")[0]
            assert provider in _APPROVED_PROVIDERS, (
                f"{agent} chain entry {entry!r} uses unapproved provider {provider!r} — "
                f"allowed: {_APPROVED_PROVIDERS}"
            )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_no_anthropic_direct_in_chain(self, agent):
        """No chain entry should use the direct 'anthropic' provider name."""
        chain = self._chain(agent)
        for entry in chain:
            provider = entry.split("/")[0]
            assert provider != "anthropic", (
                f"{agent} chain entry {entry!r} uses direct Anthropic provider — "
                f"use openrouter/anthropic/claude-sonnet-4-6 instead"
            )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_no_mistral_in_active_chain(self, agent):
        """Mistral is experimental — must not appear in any active agent chain."""
        chain = self._chain(agent)
        for entry in chain:
            provider = entry.split("/")[0]
            assert provider != "mistral", (
                f"{agent} chain entry {entry!r} uses direct Mistral provider — "
                f"Mistral is experimental and not in any active chain"
            )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_chain_is_nonempty(self, agent):
        """Every active agent must have at least one model in its chain."""
        chain = self._chain(agent)
        assert len(chain) >= 1, f"{agent} chain is empty"

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_chain_has_multiple_fallbacks(self, agent):
        """Every active agent should have at least 2 entries for resilience."""
        chain = self._chain(agent)
        assert len(chain) >= 2, (
            f"{agent} chain has only {len(chain)} entry — add fallbacks for resilience"
        )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_free_chain_last_entry_is_local_when_enabled(self, agent, monkeypatch):
        """Free profile with LOCAL_MODEL_ENABLED=1: last entry must be the local model."""
        monkeypatch.setenv("MODEL_PROFILE", "free")
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "1")
        chain = get_chain(agent)
        assert chain[-1].startswith("local/"), (
            f"Free profile {agent} last entry is {chain[-1]!r} — "
            f"expected local/... as the ultimate offline fallback"
        )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_free_chain_no_local_when_disabled(self, agent, monkeypatch):
        """Free profile with LOCAL_MODEL_ENABLED=0: no local/ entries in chain."""
        monkeypatch.setenv("MODEL_PROFILE", "free")
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "0")
        chain = get_chain(agent)
        local_entries = [e for e in chain if e.startswith("local/")]
        assert not local_entries, (
            f"LOCAL_MODEL_ENABLED=0 but {agent} chain still contains: {local_entries}"
        )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_paid_profile_qwen_is_primary(self, agent, monkeypatch):
        """Paid profile: qwen3.6-plus must be the primary model."""
        monkeypatch.setenv("MODEL_PROFILE", "paid")
        chain = get_chain(agent)
        assert chain[0] == "openrouter/qwen/qwen3.6-plus", (
            f"Paid profile {agent} primary is {chain[0]!r}, expected openrouter/qwen/qwen3.6-plus"
        )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_paid_profile_glm_is_second(self, agent, monkeypatch):
        """Paid profile: glm-5.1 must be the second entry."""
        monkeypatch.setenv("MODEL_PROFILE", "paid")
        chain = get_chain(agent)
        assert len(chain) >= 2
        assert chain[1] == "openrouter/z-ai/glm-5.1", (
            f"Paid profile {agent} second entry is {chain[1]!r}, expected openrouter/z-ai/glm-5.1"
        )

    @pytest.mark.parametrize("agent", ["feature", "test", "review", "devops"])
    def test_paid_profile_chain_has_three_entries(self, agent, monkeypatch):
        """Paid profile: exactly 3-entry chain (qwen → glm → gemini)."""
        monkeypatch.setenv("MODEL_PROFILE", "paid")
        chain = get_chain(agent)
        assert len(chain) == 3, f"Paid profile {agent} chain has {len(chain)} entries, expected 3"


# ---------------------------------------------------------------------------
# Task planner chain
# ---------------------------------------------------------------------------


class TestPlannerChain:
    def test_planner_uses_approved_providers(self, monkeypatch):
        """Task planner entries must use openrouter or local — no direct SDK providers."""
        monkeypatch.setenv("LOCAL_MODEL_ENABLED", "1")
        for provider, model in get_chain_tuples("task_planner"):
            assert provider in _APPROVED_PROVIDERS, (
                f"Task planner entry ({provider!r}, {model!r}) uses unapproved provider"
            )

    def test_planner_primary_is_openrouter(self):
        """Planner primary must route through OpenRouter (not local — want cloud first)."""
        first_provider, first_model = get_chain_tuples("task_planner")[0]
        assert first_provider == "openrouter", (
            "Planner primary must use OpenRouter for cost visibility; local is fallback only"
        )

    def test_planner_has_at_least_two_entries(self):
        """Task planner needs a fallback in case the primary is rate-limited."""
        chain = get_chain("task_planner")
        assert len(chain) >= 2, "Task planner must have at least a primary and one fallback"

    def test_paid_planner_has_qwen(self, monkeypatch):
        """Paid profile: qwen3.6-plus must appear in the planner chain."""
        monkeypatch.setenv("MODEL_PROFILE", "paid")
        models = [model for _, model in get_chain_tuples("task_planner")]
        assert "qwen/qwen3.6-plus" in models, (
            "Paid profile: qwen3.6-plus is the reliable JSON-capable model for task planning"
        )
