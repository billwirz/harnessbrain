"""
providers/base.py

Abstract base class for all LLM providers.

Each provider must normalise its API response into a common
ProviderResponse so agent_runner.py can handle all providers
identically, including tool_use blocks.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict


@dataclass
class ProviderResponse:
    stop_reason: str  # "end_turn" | "tool_use" | "max_tokens" | "error"
    text: str  # concatenated text content
    tool_calls: list[ToolUseBlock] = field(default_factory=list)
    raw: Any = None  # original provider response for debugging


# Exceptions that trigger a provider fallback
TOKEN_LIMIT_ERRORS = (
    "context_length_exceeded",
    "max_tokens",
    "rate_limit_exceeded",
    "overloaded",
)


class LLMProvider(ABC):
    """
    Implement this interface for each model provider.
    The agent_runner calls `complete()` and handles ProviderResponse uniformly.
    """

    name: str = "base"

    @abstractmethod
    def complete(
        self,
        model: str,
        system: str,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int = 8192,
        temperature: float = 0.2,
    ) -> ProviderResponse:
        """
        Send a completion request and return a normalised ProviderResponse.
        Raise ProviderTokenLimitError if the context window is exceeded.
        Raise ProviderRateLimitError if rate-limited.
        """

    def is_token_limit_error(self, exc: Exception) -> bool:
        """Return True if exc indicates a context/token limit was hit."""
        msg = str(exc).lower()
        return any(e in msg for e in TOKEN_LIMIT_ERRORS)


class ProviderTokenLimitError(Exception):
    """Raised when a provider rejects the request due to context length."""


class ProviderRateLimitError(Exception):
    """Raised when a provider is rate-limiting the caller."""


class ProviderCapabilityError(Exception):
    """
    Raised when a provider completes API calls normally but the model cannot
    make progress on the task — e.g. exhausted the iteration budget without
    reaching end_turn, or looped on the same tool call despite a warning.
    Triggers fallback to the next provider in the chain without context trimming.
    """
