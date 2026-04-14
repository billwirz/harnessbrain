"""
providers/openrouter_credits.py

OpenRouter credit/usage monitoring via the management API.

The inference API (OPENROUTER_API_KEY) is separate from the management API
(OPENROUTER_MANAGEMENT_KEY). The management key can query account-level credit
balance and aggregate usage without risk of accidentally making model calls.

API endpoint: GET https://openrouter.ai/api/v1/auth/key
Returns:
  {
    "data": {
      "label": "...",
      "usage": 1.23,          # USD spent total
      "limit": 10.00,         # USD limit (null = unlimited)
      "is_free_tier": false,
      "rate_limit": { "requests": 200, "interval": "10s" }
    }
  }

Usage:
  from providers.openrouter_credits import fetch_credits, format_credit_summary
  info = fetch_credits()          # returns CreditInfo or None if key not set
  print(format_credit_summary(info))
"""

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# GET /api/v1/credits — account-level prepaid balance (total_credits, total_usage)
# This is the correct endpoint; /api/v1/auth/key only shows per-KEY limits which
# are separate from account credits and can be exhausted even with credits remaining.
_CREDITS_URL = "https://openrouter.ai/api/v1/credits"

# Env var controlling the low-balance warning threshold (USD).
# Set to 0 to disable warnings.
_DEFAULT_LOW_BALANCE_THRESHOLD = 2.0


@dataclass
class CreditInfo:
    total_credits: float  # total USD purchased/added to account
    total_usage: float  # total USD spent across all keys

    @property
    def remaining(self) -> float:
        """Remaining account balance in USD (never negative)."""
        return max(0.0, self.total_credits - self.total_usage)

    @property
    def low_balance_threshold(self) -> float:
        return float(
            os.environ.get("LOW_OPENROUTER_CREDITS_THRESHOLD", _DEFAULT_LOW_BALANCE_THRESHOLD)
        )

    @property
    def is_low(self) -> bool:
        """True when remaining balance is below the configured threshold."""
        return self.remaining < self.low_balance_threshold


def fetch_credits() -> "CreditInfo | None":
    """
    Fetch OpenRouter account credit balance from /api/v1/credits.

    Uses OPENROUTER_API_KEY (the inference key) since the credits endpoint
    is authenticated per-user, not per-key type.
    OPENROUTER_MANAGEMENT_KEY is used as fallback if the inference key is absent.

    NOTE: /api/v1/auth/key shows per-KEY spending limits — these are separate
    from account credits and can be $0 remaining even when account has balance.
    Always use /api/v1/credits for the true account balance.

    Returns CreditInfo on success, None if no key is configured or the request
    fails (error is logged, not raised — monitoring must not interrupt the loop).
    """
    key = (
        os.environ.get("OPENROUTER_API_KEY", "").strip()
        or os.environ.get("OPENROUTER_MANAGEMENT_KEY", "").strip()
    )
    if not key:
        logger.debug("No OpenRouter key set — skipping credit check")
        return None

    req = urllib.request.Request(
        _CREDITS_URL,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        logger.warning("OpenRouter credits check failed: HTTP %s %s", e.code, e.reason)
        return None
    except Exception as e:
        logger.warning("OpenRouter credits check failed: %s", e)
        return None

    data = raw.get("data", {})
    return CreditInfo(
        total_credits=float(data.get("total_credits") or 0.0),
        total_usage=float(data.get("total_usage") or 0.0),
    )


def format_credit_summary(info: "CreditInfo | None") -> str:
    """Return a one-line human-readable summary suitable for logs or Telegram."""
    if info is None:
        return "OpenRouter credits: key not configured"

    parts = [
        f"used ${info.total_usage:.4f}",
        f"remaining ${info.remaining:.2f}",
        f"of ${info.total_credits:.2f} total",
    ]
    status = " LOW BALANCE" if info.is_low else ""
    return f"OpenRouter credits: {', '.join(parts)}{status}"
