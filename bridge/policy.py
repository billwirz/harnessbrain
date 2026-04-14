"""
bridge/policy.py

Sender allowlist and per-sender rate limiting.
All policy decisions are made here before messages reach the orchestrator.
"""

import os
import time
from collections import defaultdict

# Comma-separated Telegram user IDs, e.g. "123456789,987654321"
ALLOWED_SENDERS = {
    s.strip() for s in os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "").split(",") if s.strip()
}


class PolicyEngine:
    def __init__(self, rate_limit: int = 10, window_seconds: int = 3600):
        self._rate_buckets: dict[str, list[float]] = defaultdict(list)
        self.rate_limit = rate_limit
        self.window_seconds = window_seconds

    def is_allowed(self, msg) -> bool:
        if ALLOWED_SENDERS and msg.sender not in ALLOWED_SENDERS:
            return False
        return self._check_rate(msg.sender)

    def _check_rate(self, sender: str) -> bool:
        now = time.time()
        cutoff = now - self.window_seconds
        self._rate_buckets[sender] = [t for t in self._rate_buckets[sender] if t > cutoff]
        if len(self._rate_buckets[sender]) >= self.rate_limit:
            return False
        self._rate_buckets[sender].append(now)
        return True

    def current_phase(self) -> int:
        return int(os.environ.get("PHASE", "1"))
