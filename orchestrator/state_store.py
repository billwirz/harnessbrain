"""
orchestrator/state_store.py

Persists task state to a local JSON file (Phase 1).
Phase 2+ can swap in a DynamoDB backend by implementing the same interface.
"""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)
_REPO_ROOT = Path(__file__).parent.parent
STATE_FILE = Path(os.environ.get("STATE_FILE", str(_REPO_ROOT / "runtime" / "agent_state.json")))


class StateStore:
    def __init__(self):
        self._state: dict = {}
        if STATE_FILE.exists():
            try:
                with open(STATE_FILE, encoding="utf-8") as f:
                    self._state = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning("Could not load state file: %s", e)

    def set(self, session_id: str, key: str, value):
        self._state.setdefault(session_id, {})[key] = value
        self._persist()

    def get(self, session_id: str, key: str, default=None):
        return self._state.get(session_id, {}).get(key, default)

    def clear_session(self, session_id: str):
        self._state.pop(session_id, None)
        self._persist()

    def _persist(self):
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self._state, f, indent=2)
        except OSError as e:
            logger.error("Failed to persist state: %s", e)
