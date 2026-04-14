"""
orchestrator/memory.py

Lightweight file-based session memory for the agent harness.

Records outcomes of agent sessions to runtime/memory/sessions.jsonl.
Provides context loading for injecting recent history into agent prompts.

No vector database or external dependencies required — simple recency-based
retrieval is sufficient for a small, self-improving harness.

Design
------
- Sessions are appended as JSONL records after each run.
- load_recent_sessions(n) returns the last n records for context injection.
- format_context_for_agent() produces a brief text block suitable for
  injecting into a system prompt so agents know what has worked before,
  and surfaces blocking issues from recent FAIL sessions so agents can
  avoid repeating the same mistakes.
- save_standing_instruction() / load_standing_instructions() persist
  user-written standing constraints (via /note or CLI) and inject them
  into every agent prompt, capped to keep token cost bounded.
- save_harness_note() writes free-form notes for human reading only
  (never injected into agent prompts).

All I/O uses encoding="utf-8" per project cross-platform rules.
"""

import contextlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_MEMORY_DIR = Path(__file__).parent.parent / "runtime" / "memory"
_SESSIONS_FILE = _MEMORY_DIR / "sessions.jsonl"
_HARNESS_NOTES_FILE = _MEMORY_DIR / "harness_notes.md"
_STANDING_INSTRUCTIONS_FILE = _MEMORY_DIR / "standing_instructions.jsonl"


# ---------------------------------------------------------------------------
# Session recording
# ---------------------------------------------------------------------------


def record_session(
    *,
    session_id: str,
    task: str,
    workspace: str,
    outcome: str,  # "pass" | "fail" | "partial" | "error"
    agents_run: list[str],
    models_used: list[str],
    verdict: str | None = None,
    notes: str | None = None,
    spend_usd: float = 0.0,
    blocking_issues: str | None = None,
) -> None:
    """
    Append a session record to the sessions log.

    outcome values:
      "pass"    — review agent gave VERDICT: PASS
      "fail"    — review agent gave VERDICT: FAIL after all retries
      "partial" — some agents completed, not all
      "error"   — unexpected exception during the run

    blocking_issues — extracted BLOCKING ISSUES text from the review agent
      output, if outcome is "fail". Injected into future runs on the same
      workspace so the feature agent knows what went wrong last time.
    """
    _MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "task": task[:300],
        "workspace": workspace,
        "outcome": outcome,
        "agents": agents_run,
        "models": models_used,
        "verdict": verdict,
        "spend_usd": spend_usd,
        "notes": notes,
        "blocking_issues": blocking_issues[:400] if blocking_issues else None,
    }
    try:
        with open(_SESSIONS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        logger.debug("Memory: recorded session %s → %s", session_id, outcome)
    except Exception as exc:
        logger.warning("Memory: could not write session record: %s", exc)


# ---------------------------------------------------------------------------
# Session loading
# ---------------------------------------------------------------------------


def load_recent_sessions(n: int = 10) -> list[dict]:
    """Load the most recent N session records. Returns [] if none found."""
    if not _SESSIONS_FILE.exists():
        return []
    records: list[dict] = []
    try:
        with open(_SESSIONS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    with contextlib.suppress(json.JSONDecodeError):
                        records.append(json.loads(line))
    except Exception as exc:
        logger.warning("Memory: could not load session records: %s", exc)
        return []
    return records[-n:] if len(records) > n else records


def load_sessions_for_workspace(workspace: str, n: int = 5) -> list[dict]:
    """Load recent sessions that targeted a specific workspace."""
    all_sessions = load_recent_sessions(100)
    ws_norm = str(Path(workspace).expanduser().resolve()) if workspace else workspace
    matching = [
        s
        for s in all_sessions
        if str(Path(s.get("workspace", "")).expanduser().resolve()) == ws_norm
    ]
    return matching[-n:]


# ---------------------------------------------------------------------------
# Standing instructions (user-written, injected into every agent prompt)
# ---------------------------------------------------------------------------


def save_standing_instruction(note: str) -> None:
    """
    Persist a standing instruction that will be injected into every future
    agent prompt.  Instructions are stored as timestamped JSONL entries so
    they can be enumerated and trimmed by recency when the file grows large.
    """
    _MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "note": note.strip(),
    }
    try:
        with open(_STANDING_INSTRUCTIONS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        logger.debug("Memory: saved standing instruction")
    except Exception as exc:
        logger.warning("Memory: could not write standing instruction: %s", exc)


def load_standing_instructions(max_chars: int = 500) -> str:
    """
    Return a text block of standing instructions for prompt injection.

    Takes the most recent entries first until max_chars is reached, so the
    file can grow unbounded on disk while the injected slice stays bounded.
    Returns "" if no instructions have been saved.
    """
    if not _STANDING_INSTRUCTIONS_FILE.exists():
        return ""
    records: list[dict] = []
    try:
        with open(_STANDING_INSTRUCTIONS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    with contextlib.suppress(json.JSONDecodeError):
                        records.append(json.loads(line))
    except Exception as exc:
        logger.warning("Memory: could not load standing instructions: %s", exc)
        return ""

    if not records:
        return ""

    # Most-recent-first, accumulate until we hit the char cap
    lines: list[str] = []
    total = 0
    for record in reversed(records):
        note = record.get("note", "").strip()
        if not note:
            continue
        entry = f"- {note}"
        if total + len(entry) + 1 > max_chars:
            break
        lines.append(entry)
        total += len(entry) + 1  # +1 for newline

    if not lines:
        return ""

    lines.reverse()  # restore chronological order for readability
    return "## Standing instructions\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# Context formatting for agent prompts
# ---------------------------------------------------------------------------


def format_context_for_agent(recent: int = 5, workspace: str | None = None) -> str:
    """
    Return a brief text block summarising recent session outcomes.
    Suitable for injecting into an agent system prompt.

    If workspace is provided, sessions for that workspace are shown first.
    FAIL sessions include their blocking issues so agents can avoid
    repeating the same mistakes.

    Standing instructions (user-written via /note or CLI) are prepended,
    capped at 500 chars to keep token cost bounded.
    """
    if workspace:
        sessions = load_sessions_for_workspace(workspace, n=recent)
        if not sessions:
            sessions = load_recent_sessions(recent)
    else:
        sessions = load_recent_sessions(recent)

    parts: list[str] = []

    # Standing instructions first — user constraints take priority
    instructions = load_standing_instructions(max_chars=500)
    if instructions:
        parts.append(instructions)

    if sessions:
        lines = ["## Recent harness sessions (memory)"]
        for s in sessions:
            ts = s.get("ts", "?")[:10]
            task = s.get("task", "?")[:80]
            outcome = s.get("outcome", "?").upper()
            verdict = s.get("verdict", "")
            verdict_str = f" [{verdict}]" if verdict else ""
            models = ", ".join(s.get("models", []))[:50]
            lines.append(f"- [{ts}] {outcome}{verdict_str}: {task!r}")
            if models:
                lines.append(f"    models: {models}")
            # Surface blocking issues only on FAIL — stale on PASS
            blocking = s.get("blocking_issues", "")
            if blocking and s.get("outcome") == "fail":
                lines.append(f"    blocking: {blocking}")
        parts.append("\n".join(lines))

    return "\n\n".join(parts)


def get_pass_rate(recent: int = 20) -> tuple[int, int]:
    """Returns (passes, total) for the last N sessions."""
    sessions = load_recent_sessions(recent)
    total = len(sessions)
    passes = sum(1 for s in sessions if s.get("outcome") == "pass")
    return passes, total


# ---------------------------------------------------------------------------
# Free-form harness notes (for human reading only — not injected into prompts)
# ---------------------------------------------------------------------------


def save_harness_note(note: str) -> None:
    """Append a free-form note to the harness notes file."""
    _MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    try:
        with open(_HARNESS_NOTES_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n## {ts}\n{note}\n")
        logger.debug("Memory: saved harness note")
    except Exception as exc:
        logger.warning("Memory: could not write harness note: %s", exc)


def load_harness_notes() -> str:
    """Load all harness notes as a single string."""
    if not _HARNESS_NOTES_FILE.exists():
        return ""
    try:
        with open(_HARNESS_NOTES_FILE, encoding="utf-8") as f:
            return f.read()
    except Exception as exc:
        logger.warning("Memory: could not load harness notes: %s", exc)
        return ""
