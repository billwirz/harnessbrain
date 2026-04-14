"""
bridge/user_prefs.py

Persistent per-user preference store, backed by runtime/user_prefs.json.

Preferences tracked per sender (Telegram user ID string):

  mode                "conversational" (default) | "structured"
  default_workspace   path/URL string or None
  recent_workspaces   list of up to 5 recent workspace strings (most-recent first)
  greeted             bool — whether we've sent the welcome message
  awaiting_workspace  bool — CCL asked for default workspace, waiting for response
  pending_task        str | None — task queued while waiting for workspace answer

The file is written atomically: new content is written to a tmp file, then
renamed over the old one to avoid partial-write corruption on a crash.
"""

import contextlib
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PREFS_FILE = Path(__file__).parent.parent / "runtime" / "user_prefs.json"
_MAX_RECENT_WORKSPACES = 5


class UserPrefs:
    """
    Thread-safe (single-process, async-safe) key-value store for per-user settings.

    Usage:
        prefs = UserPrefs()
        p = prefs.get("123456789")          # returns dict (copy), never raises
        p["mode"] = "structured"
        prefs.save("123456789", p)          # persists immediately
        prefs.update("123456789", mode="structured")  # shorthand
    """

    def __init__(self, path: Path = _PREFS_FILE):
        self._path = path
        self._data: dict[str, dict] = {}
        self._load()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get(self, sender: str) -> dict:
        """Return a copy of the sender's prefs dict (never raises, returns {} for new users)."""
        return dict(self._data.get(str(sender), {}))

    def save(self, sender: str, prefs: dict) -> None:
        """Overwrite the sender's entire prefs dict and flush to disk."""
        self._data[str(sender)] = dict(prefs)
        self._flush()

    def update(self, sender: str, **kwargs: Any) -> dict:
        """Merge kwargs into the sender's prefs dict, flush to disk, return updated dict."""
        entry = self._data.setdefault(str(sender), {})
        entry.update(kwargs)
        self._flush()
        return dict(entry)

    def add_recent_workspace(self, sender: str, workspace: str) -> None:
        """
        Prepend *workspace* to the sender's recent_workspaces list.
        Deduplicates and caps at _MAX_RECENT_WORKSPACES entries.
        """
        entry = self._data.setdefault(str(sender), {})
        recents: list[str] = entry.get("recent_workspaces", [])
        # Move to front if already present
        recents = [w for w in recents if w != workspace]
        recents.insert(0, workspace)
        entry["recent_workspaces"] = recents[:_MAX_RECENT_WORKSPACES]
        self._flush()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self._data = loaded
        except Exception as exc:
            logger.warning("Could not load user prefs from %s: %s", self._path, exc)

    def _flush(self) -> None:
        """Write the in-memory state to disk atomically."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, ensure_ascii=False)
            tmp.replace(self._path)
        except Exception as exc:
            logger.error("Could not save user prefs to %s: %s", self._path, exc)
            with contextlib.suppress(Exception):
                tmp.unlink(missing_ok=True)
