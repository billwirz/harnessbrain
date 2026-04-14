"""
config/models_loader.py

Single source of truth for model escalation chains.

Usage
-----
    from config.models_loader import get_chain, get_chain_tuples

    # List of "provider/model" strings, e.g. ["openrouter/qwen/qwen3.6-plus", ...]
    chain = get_chain("feature")

    # List of (provider, model) tuples, e.g. [("openrouter", "qwen/qwen3.6-plus"), ...]
    tuples = get_chain_tuples("task_planner")

    # Name of the currently active profile
    profile = active_profile()

Active profile
--------------
    1. MODEL_PROFILE env var  (highest priority)
    2. active_profile field in config/models.yaml  (default)

    Set MODEL_PROFILE=paid  → paid profile (best-value models)
    Set MODEL_PROFILE=free  → free-tier models (fill in models.yaml first)

Component names
---------------
    Agents:    "feature", "test", "review", "devops", "conversation"
    Named:     "task_planner"  — task decomposition LLM (JSON-only, no tools)
               "ccl"           — Conversational Command Layer LLM
    Any component not listed in overrides falls back to the capability_ladder.
"""

import os
from functools import cache
from pathlib import Path

import yaml

_CONFIG_PATH = Path(__file__).parent / "models.yaml"


@cache
def _load() -> dict:
    with open(_CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def active_profile() -> str:
    """Return the name of the currently active profile."""
    raw = _load()
    default = raw.get("active_profile", "paid")
    return os.environ.get("MODEL_PROFILE", default)


def get_chain(component: str) -> list[str]:
    """
    Return the escalation chain for *component* as a list of
    "provider/model" strings, e.g. ["openrouter/qwen/qwen3.6-plus", ...].

    Falls back to the profile's capability_ladder when the component has no
    override.  Raises ValueError if the resolved chain is empty.

    Local model entries (provider "local/...") are included only when
    LOCAL_MODEL_ENABLED=1 (default).  Set LOCAL_MODEL_ENABLED=0 to exclude
    them (useful in CI or environments without Ollama installed).
    """
    raw = _load()
    profile_name = active_profile()
    try:
        profile = raw["profiles"][profile_name]
    except KeyError as exc:
        raise ValueError(
            f"Unknown MODEL_PROFILE {profile_name!r}. Valid profiles: {list(raw['profiles'])}"
        ) from exc

    overrides = profile.get("overrides") or {}
    chain = list(overrides.get(component) or profile.get("capability_ladder") or [])

    # Strip local-model entries when LOCAL_MODEL_ENABLED is not "1".
    # Read at call-time (not module-load) so env var changes in tests take effect.
    if os.environ.get("LOCAL_MODEL_ENABLED", "1") != "1":
        chain = [e for e in chain if not e.startswith("local/")]

    if not chain:
        raise ValueError(
            f"Model chain for {component!r} is empty in profile {profile_name!r}. "
            f"Fill in config/models.yaml or switch profiles with MODEL_PROFILE=paid."
        )
    return chain


def get_chain_tuples(component: str) -> list[tuple[str, str]]:
    """
    Return the escalation chain as (provider, model) tuples.
    "openrouter/qwen/qwen3.6-plus" → ("openrouter", "qwen/qwen3.6-plus")
    """
    return [_parse_entry(entry) for entry in get_chain(component)]


def _parse_entry(entry: str) -> tuple[str, str]:
    """Split "openrouter/qwen/qwen3.6-plus" → ("openrouter", "qwen/qwen3.6-plus")."""
    provider, _, model = entry.partition("/")
    if not provider or not model:
        raise ValueError(
            f"Invalid model entry {entry!r} in config/models.yaml — "
            f"expected 'provider/model' format"
        )
    return provider, model
