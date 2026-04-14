"""
bridge/router.py

Policy engine and message router.
- Validates sender against allowlist and rate limits
- Detects APPROVE/DENY responses and routes to approval gate
- Routes all other messages to the task planner → agent runner

Workspace targeting
-------------------
Users can prefix any message with a target repository to make agents work on
an external project instead of the harness's own directory.

Supported prefix formats (case-insensitive label, flexible separator):

    repo: ~/projects/myapp  add a dark mode toggle
    project: /abs/path/to/repo — fix the login bug
    @~/myapp: implement OAuth
    target: https://github.com/org/repo  add unit tests

The prefix is stripped before the message reaches the task planner, so the
planner only sees the actual task description. The resolved workspace path is
passed to execute_task_list() so all agent tool calls operate in that directory.

If no prefix is found, behaviour is unchanged (agents work in PROJECT_ROOT).
"""

import asyncio
import logging
import re
from pathlib import Path

from bridge.policy import PolicyEngine
from bridge.schemas import InboundMessage
from bridge.telegram_client import TelegramClient

logger = logging.getLogger(__name__)

APPROVAL_PATTERN = re.compile(r"^(APPROVE|DENY)\s+([A-Z0-9]{8})$")
CONTINUE_PATTERN = re.compile(r"^continue$", re.IGNORECASE)
CANCEL_PATTERN = re.compile(r"^cancel$", re.IGNORECASE)
NOTE_PATTERN = re.compile(r"^/note\s+(.+)", re.IGNORECASE | re.DOTALL)

# Matches a labelled prefix (repo/project/target/@) followed by a path or URL,
# then an optional separator (colon, dash, em-dash, or whitespace only).
# Group 1: the path or URL.
# Group 2: the remainder of the message (the actual task description).
_TARGET_PREFIX_RE = re.compile(
    r"^(?:(?:repo|project|target)\s*:\s*|@\s*)"  # required labelled prefix
    r"("
    r"(?:~|/)[^\s:,]+"  # Unix absolute or home-relative (colons are separators)
    r"|[A-Za-z]:[/\\][^\s:,]+"  # Windows drive path; colon appears only in drive prefix
    r"|https?://\S+"  # HTTPS URL
    r"|git@\S+"  # SSH URL
    r")"
    r"(?:\s*[:\-\u2013\u2014]\s*|\s+)"  # separator
    r"(.*)",  # task text
    re.IGNORECASE | re.DOTALL,
)

# Matches a bare Windows drive path (e.g. C:\Users\billa\Code\arena) with no
# label prefix required. Windows drive paths are unambiguous — they can't be
# mistaken for a plain task description — so they don't need a keyword prefix.
# Group 1: the Windows path.
# Group 2: the remainder of the message (the actual task description).
_BARE_WINDOWS_PATH_RE = re.compile(
    r"^([A-Za-z]:[/\\][^\s:,]+)"  # Windows drive path (bare, no label)
    r"(?:\s*[:\-\u2013\u2014]\s*|\s+)"  # separator
    r"(.*)",  # task text
    re.DOTALL,
)


def _parse_target(text: str) -> tuple[str | None, str]:
    """
    Check whether *text* starts with a workspace target prefix.

    Returns (target, task_text) where *target* is a path/URL string (or None)
    and *task_text* is the remainder of the message to pass to the planner.

    Supported formats:
    - Labelled:  repo: /path  task / project: C:\\path — task / @~/path task
    - Bare Windows path (no label required): C:\\Users\\billa\\Code\\arena - task
    """
    m = _TARGET_PREFIX_RE.match(text.strip())
    if m:
        return m.group(1), m.group(2).strip()
    m = _BARE_WINDOWS_PATH_RE.match(text.strip())
    if m:
        return m.group(1), m.group(2).strip()
    return None, text


class Router:
    def __init__(self, runner, planner, telegram_client=None):
        self.runner = runner
        self.planner = planner
        self.policy = PolicyEngine()
        # If provided, all outbound notifications use this client instead of
        # instantiating a fresh TelegramClient per message. Pass a
        # MockTelegramClient here for local debugging or tests.
        self._telegram_client = telegram_client

    async def handle_message(self, msg: InboundMessage):
        if not self.policy.is_allowed(msg):
            logger.warning("Message blocked by policy from sender: %s", msg.sender)
            return

        # Approval response: "APPROVE ABCD1234" or "DENY ABCD1234"
        match = APPROVAL_PATTERN.match(msg.text.strip().upper())
        if match:
            action, token = match.group(1), match.group(2)
            self.runner.gate.resolve_approval(token, action == "APPROVE")
            return

        # "Continue" — resume an interrupted session from checkpoint
        if CONTINUE_PATTERN.match(msg.text.strip()):
            asyncio.create_task(self._resume_session(msg))
            return

        # "CANCEL" — stop the running session for this sender
        if CANCEL_PATTERN.match(msg.text.strip()):
            notifier = self._make_notifier(msg.sender)
            cancelled = self.runner.cancellations.cancel(
                msg.session_id, reason="user requested via CANCEL"
            )
            if cancelled:
                await notifier("Cancelling — the agent will stop after its current step.")
            else:
                await notifier("No active task to cancel.")
            return

        # "/note <text>" — save a standing instruction injected into every future agent prompt
        note_match = NOTE_PATTERN.match(msg.text.strip())
        if note_match:
            notifier = self._make_notifier(msg.sender)
            note_text = note_match.group(1).strip()
            try:
                from orchestrator.memory import (
                    load_standing_instructions,
                    save_standing_instruction,
                )

                save_standing_instruction(note_text)
                current = load_standing_instructions(max_chars=500)
                reply = f"Standing instruction saved: {note_text!r}"
                if current:
                    reply += f"\n\nAll active instructions:\n{current}"
            except Exception as exc:
                reply = f"Could not save instruction: {exc}"
            await notifier(reply)
            return

        # New task
        asyncio.create_task(self._run_task(msg))

    async def _resume_session(self, msg: InboundMessage):
        notifier = self._make_notifier(msg.sender)
        tasks = self.runner.state.get(msg.session_id, "task_queue")
        if not tasks:
            await notifier("No interrupted session found for your chat. Send a new task to start.")
            return
        completed = self.runner.state.get(msg.session_id, "completed_agents") or []
        remaining = [t for t in tasks if t["agent"] not in completed]
        logger.info("Resuming session %s: %d task(s) remaining", msg.session_id, len(remaining))

        # Restore the workspace that was active when the session started.
        workspace_root_str = self.runner.state.get(msg.session_id, "workspace_root")
        workspace_root = Path(workspace_root_str) if workspace_root_str else None

        await notifier(f"Resuming session — {len(remaining)} task(s) remaining...")
        await self.runner.execute_task_list(
            tasks=tasks,
            session_id=msg.session_id,
            notify_fn=notifier,
            workspace_root=workspace_root,
        )

    async def _run_task(self, msg: InboundMessage):
        phase = self.policy.current_phase()
        notifier = self._make_notifier(msg.sender)

        target_str, task_text = _parse_target(msg.text)
        workspace_root: Path | None = None

        if target_str:
            try:
                workspace_root = self.runner.workspaces.setup(msg.session_id, target_str)
                await notifier(f"Workspace: {workspace_root}")
            except Exception as exc:
                await notifier(f"Could not set up workspace for {target_str!r}: {exc}")
                return
        else:
            task_text = msg.text  # no prefix — use full message as-is

        tasks = self.planner.plan(task_text, phase=phase)
        await self.runner.execute_task_list(
            tasks=tasks,
            session_id=msg.session_id,
            notify_fn=notifier,
            workspace_root=workspace_root,
        )

    def _make_notifier(self, sender: str):
        client = self._telegram_client or TelegramClient()

        async def notify(text: str, media_path: str = None):
            await client.send_message(text, to=sender, media_path=media_path)

        return notify
