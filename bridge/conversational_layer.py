"""
bridge/conversational_layer.py

Conversational Command Layer (CCL) — sits between the Telegram bot and the Router.

Responsibilities
----------------
1. **Inbound translation** — converts natural-language user messages into the
   structured commands the router expects (repo: prefix, plain task text).
   Uses a cheap LLM (free tier via OpenRouter) to parse intent, but only when
   the message is genuinely ambiguous — structured messages (paths, URLs) are
   handled deterministically without any LLM call.

2. **Outbound humanization** — wraps the Telegram client so every system
   message (approval requests, agent summaries, errors) is rewritten into
   friendly, readable prose before reaching the user.

3. **Proactive onboarding** — greets new users and asks for their default
   workspace so they never have to type "repo: ~/path" again.

4. **User preference management** — remembers workspace, mode, and recent
   repos across conversations.

5. **Mode switching** — users can switch between:
     - conversational (default): LLM-translated I/O
     - structured: raw technical output, no translation

6. **Workspace retry loop** — when a workspace path doesn't exist, the CCL
   saves the pending task and retries automatically when the user signals
   that the folder is ready (says "done", "created", or sends a corrected path).

Message flow
------------
  TelegramBot
      │ handle_message(msg)
      ▼
  ConversationalLayer.handle_message(msg)       ← inbound intercept
      │  APPROVE/DENY/Continue → pass straight to Router
      │  mode-switch keyword   → update prefs, reply, done
      │  pending_workspace_retry + retry signal → re-route original task
      │  new user              → greet + ask for workspace
      │  awaiting workspace    → validate path, save, re-queue task
      │  structured mode       → pass straight to Router
      │  message has path      → fast-path extract + validate, no LLM
      │  conversational mode   → LLM intent parse → route
      ▼
  Router.handle_message(modified_msg)

  Router._make_notifier(sender) → ConversationalClient.send_message(text, to, media)
      │  structured mode → forward as-is
      │  media (photo)   → forward as-is
      │  conversational  → LLM humanize → forward
      ▼
  inner TelegramClient / MockTelegramClient

Design notes
------------
- Fast-path: messages containing a recognizable path or URL are parsed
  deterministically (regex). LLM is NOT called. This eliminates the most
  common failure mode where free models return invalid JSON for structured input.
- LLM calls are synchronous (provider.complete is a blocking HTTP request).
  They are offloaded to asyncio.to_thread() so the event loop stays alive.
- On any LLM failure the layer falls back to transparent pass-through, so the
  system remains functional even if the CCL's model is unavailable.
- All I/O uses encoding="utf-8" per project cross-platform rules.
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from bridge.schemas import InboundMessage
from bridge.user_prefs import UserPrefs

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Patterns that must NEVER be intercepted — they drive the approval protocol
# ---------------------------------------------------------------------------
_APPROVAL_RE = re.compile(r"^(APPROVE|DENY)\s+[A-Z0-9]{8}$", re.IGNORECASE)
_CONTINUE_RE = re.compile(r"^continue$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Conversational approval / denial phrases (conversational mode only)
# Matched when there is already a pending approval gate for the session so
# the user never has to copy-paste "APPROVE XXXXXXXX".
# ---------------------------------------------------------------------------
_CONV_APPROVE_RE = re.compile(
    r"^\s*("
    r"ok|okay|sure|yes|yeah|yep|yup"
    r"|go\s+for\s+it|go\s+ahead"
    r"|do\s+that|do\s+it"
    r"|approve|approved|confirm|confirmed"
    r"|sounds\s+good|looks\s+good"
    r"|make\s+it\s+so|proceed"
    r"|let.{0,2}s\s+(go|do\s+it)"
    r")\s*[.!]?\s*$",
    re.IGNORECASE,
)
_CONV_DENY_RE = re.compile(
    r"^\s*("
    r"no|nope|nah"
    r"|deny|denied|reject|rejected"
    r"|don.{0,2}t|don.{0,2}t\s+do\s+(it|that)"
    r"|stop\s+(it|that)|abort|skip\s+it"
    r"|hold\s+on|wait|not\s+now"
    r")\s*[.!]?\s*$",
    re.IGNORECASE,
)

# Fast-path mode-switch detection (no LLM needed)
_STRUCTURED_MODE_RE = re.compile(
    r"\b(structured|raw|developer|technical|dev)\s*(mode|output)?\b"
    r"|turn\s+off\s+conversational"
    r"|disable\s+conversational"
    r"|no\s+fluff"
    r"|show\s+raw",
    re.IGNORECASE,
)
_CONVERSATIONAL_MODE_RE = re.compile(
    r"\b(conversational|friendly|natural)\s*(mode)?\b"
    r"|turn\s+on\s+conversational"
    r"|enable\s+conversational",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Fast-path workspace detection — same logic as router._parse_target
# (duplicated here to avoid circular imports; keep in sync with router.py)
# ---------------------------------------------------------------------------

# Labelled prefix: repo:/project:/target:/@  followed by a path or URL
_TARGET_PREFIX_RE = re.compile(
    r"^(?:(?:repo|project|target)\s*:\s*|@\s*)"
    r"("
    r"(?:~|/)[^\s:,]+"  # Unix absolute or home-relative
    r"|[A-Za-z]:[/\\][^\s:,]+"  # Windows drive path
    r"|https?://\S+"  # HTTPS URL
    r"|git@\S+"  # SSH URL
    r")"
    r"(?:\s*[:\-\u2013\u2014]\s*|\s+)"
    r"(.*)",
    re.IGNORECASE | re.DOTALL,
)

# Bare Windows drive path (no label required — unambiguous)
_BARE_WINDOWS_PATH_RE = re.compile(
    r"^([A-Za-z]:[/\\][^\s:,]+)"
    r"(?:\s*[:\-\u2013\u2014]\s*|\s+)"
    r"(.*)",
    re.DOTALL,
)

# Detects a message that looks like JUST a workspace path with no task text
# (user responding to "what workspace?" or setting a new default)
_PATH_ONLY_RE = re.compile(
    r"^\s*("
    r"~[/\\]\S*"  # ~/relative
    r"|/\S+"  # Unix absolute
    r"|[A-Za-z]:[/\\]\S*"  # Windows drive
    r"|https?://\S+"  # HTTPS URL
    r"|git@\S+"  # SSH URL
    r")\s*$",
    re.IGNORECASE,
)

# Retry / acknowledgment phrases for "I've created the folder"
_RETRY_RE = re.compile(
    r"^\s*("
    r"done|ready|ok|yes|yep|yeah"
    r"|created|fixed|made\s+it"
    r"|try\s+again|retry"
    r"|folder.{0,20}(created|ready|done|exists)"
    r"|i.{0,5}(created|made|done\s+it|fixed\s+it)"
    r")\s*[.!]?\s*$",
    re.IGNORECASE,
)


def _is_url(target: str) -> bool:
    return target.startswith(("http://", "https://", "git@", "ssh://"))


def _fast_parse_workspace(text: str) -> tuple[str | None, str]:
    """
    Try to extract (workspace, task_text) from text using regex alone.
    Returns (None, text) if no workspace pattern is found.
    Mirrors router._parse_target logic — keep in sync.
    """
    m = _TARGET_PREFIX_RE.match(text.strip())
    if m:
        return m.group(1), m.group(2).strip()
    m = _BARE_WINDOWS_PATH_RE.match(text.strip())
    if m:
        return m.group(1), m.group(2).strip()
    return None, text


def _ccl_chain() -> list[tuple[str, str]]:
    """Load the CCL model chain from the active models profile."""
    from config.models_loader import get_chain_tuples

    return get_chain_tuples("ccl")


# Load system prompts once at import time
_PROMPTS_DIR = Path(__file__).parent.parent / "agents" / "prompts"


def _load_prompt(filename: str) -> str:
    path = _PROMPTS_DIR / filename
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception as exc:
        logger.error("Could not load CCL prompt %s: %s", path, exc)
        return ""


_INBOUND_SYSTEM = _load_prompt("conversation_inbound_system.md")
_OUTBOUND_SYSTEM = _load_prompt("conversation_outbound_system.md")

# JSON fence stripper (some models wrap output in ```json … ```)
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def _strip_fence(text: str) -> str:
    m = _FENCE_RE.match(text.strip())
    return m.group(1).strip() if m else text.strip()


def _build_welcome_message(prefs: dict) -> str:
    """
    Build the first-contact greeting shown to new users.

    Covers:
    - What the system is
    - What preferences are remembered (bridge/user_prefs.py → runtime/user_prefs.json)
    - Active model tier and mode
    - Raw command reference
    - Conversational shortcut reference
    """
    try:
        from config.models_loader import get_active_profile

        profile = get_active_profile()
    except Exception:
        profile = "unknown"

    mode = prefs.get("mode", "conversational")
    workspace = prefs.get("default_workspace") or "not set"

    return (
        "Hey! I'm your agent coding assistant — a multi-agent pyramid that plans, codes, tests, and reviews.\n\n"
        "Your preferences are stored in bridge/user_prefs.py → runtime/user_prefs.json:\n"
        f"  Workspace : {workspace}\n"
        f"  Mode      : {mode}\n"
        f"  Tier      : {profile}  (switch with MODEL_PROFILE env var)\n\n"
        "Raw commands:\n"
        "  APPROVE <token>      confirm a gated action\n"
        "  DENY <token>         reject a gated action\n"
        "  CANCEL               stop the running task\n"
        "  continue             resume an interrupted session\n"
        "  /review              trigger the review agent on the current diff\n"
        "  /note <text>         add a standing instruction injected into every agent prompt\n"
        "  raw mode             switch to unfiltered technical output\n"
        "  conversational mode  switch back\n\n"
        "Conversational shortcuts (in conversational mode — no token needed):\n"
        "  ok / sure / go for it / yep / approve   → approve a pending action\n"
        "  no / nope / deny / don't do it           → deny a pending action\n\n"
        "What's your primary workspace? Send me a repo path (e.g. ~/projects/myapp) "
        "or a GitHub URL and I'll remember it. I'll then get started on your request."
    )


def _call_llm(system: str, user_content: str, max_tokens: int = 512) -> str:
    """
    Synchronous LLM call.  Tries the primary CCL model then the fallback.
    Returns the raw text response, or raises on total failure.
    """
    from providers import get_provider

    for provider_name, model in _ccl_chain():
        try:
            provider = get_provider(provider_name)
            response = provider.complete(
                model=model,
                system=system,
                messages=[{"role": "user", "content": user_content}],
                tools=[],
                max_tokens=max_tokens,
                temperature=0.2,
            )
            if response.text.strip():
                return response.text
        except Exception as exc:  # noqa: PERF203 — try-except intentional in fallback loop
            logger.warning("CCL LLM %s/%s failed: %s", provider_name, model, exc)

    raise RuntimeError("All CCL LLM providers failed")


# ---------------------------------------------------------------------------
# ConversationalClient — wraps any send_message-compatible client
# ---------------------------------------------------------------------------


class ConversationalClient:
    """
    Drop-in replacement for TelegramClient / MockTelegramClient.

    For senders in conversational mode, outbound text is humanized through a
    cheap LLM before being forwarded to the inner client.  Photos are never
    translated (caption quality matters less than the image).

    The inner client's interface: send_message(text, to=None, media_path=None)
    """

    def __init__(self, inner_client: Any, prefs: UserPrefs, admin_chat_id: str | None = None):
        self._inner = inner_client
        self._prefs = prefs
        self._admin_chat_id = str(admin_chat_id) if admin_chat_id else None

    async def send_message(self, text: str, to: str | int | None = None, media_path: str = None):
        sender = str(to) if to is not None else self._admin_chat_id

        # Always forward photos as-is; humanization adds little value to captions
        if media_path:
            await self._inner.send_message(text, to=to, media_path=media_path)
            return

        # Check whether this sender wants conversational output
        if sender:
            prefs = self._prefs.get(sender)
            if prefs.get("mode", "conversational") == "conversational":
                text = await self._humanize(text, sender)

        await self._inner.send_message(text, to=to, media_path=media_path)

    async def _humanize(self, text: str, sender: str) -> str:
        """Run the outbound LLM humanizer; fall back to raw text on any error."""
        if not _OUTBOUND_SYSTEM:
            return text
        # Short messages that are already plain English don't need translation
        if len(text) <= 80 and "\n" not in text:
            return text
        try:
            humanized = await asyncio.to_thread(_call_llm, _OUTBOUND_SYSTEM, text, 400)
            return humanized.strip() or text
        except Exception as exc:
            logger.warning("CCL outbound humanizer failed for sender %s: %s", sender, exc)
            return text


# ---------------------------------------------------------------------------
# ConversationalLayer — inbound middleware
# ---------------------------------------------------------------------------


class ConversationalLayer:
    """
    Wraps the Router with a conversational pre-processing layer.

    Exposes the same handle_message(InboundMessage) interface as Router so it
    can be dropped in wherever a router is expected.
    """

    def __init__(self, router, prefs: UserPrefs, conv_client: ConversationalClient, gate=None):
        self._router = router
        self._prefs = prefs
        self._conv_client = conv_client
        # Optional ApprovalGate reference — enables conversational approval resolution
        # (user says "ok" instead of "APPROVE XXXXXXXX" in conversational mode).
        self._gate = gate

    # ------------------------------------------------------------------
    # Main entry point (same interface as Router)
    # ------------------------------------------------------------------

    async def handle_message(self, msg: InboundMessage) -> None:
        text = msg.text.strip()

        # ── Protocol messages: NEVER intercept ─────────────────────────
        # APPROVE/DENY, Continue, and CANCEL are structural commands — pass
        # straight to the router without any LLM translation.
        if (
            _APPROVAL_RE.match(text.upper())
            or _CONTINUE_RE.match(text)
            or re.match(r"^cancel$", text, re.IGNORECASE)
        ):
            await self._router.handle_message(msg)
            return

        # ── Mode-switch fast path (regex, no LLM) ──────────────────────
        if _STRUCTURED_MODE_RE.search(text):
            self._prefs.update(msg.sender, mode="structured")
            await self._send(
                msg.sender,
                "Switched to structured mode — raw output. Send 'conversational mode' to switch back.",
            )
            return

        if _CONVERSATIONAL_MODE_RE.search(text):
            self._prefs.update(msg.sender, mode="conversational")
            await self._send(msg.sender, "Switched to conversational mode.")
            return

        prefs = self._prefs.get(msg.sender)

        # ── Conversational approval / denial (conversational mode only) ─────
        # If the user is in conversational mode and there is a pending approval
        # gate for their session, a friendly phrase resolves it — no token needed.
        # Exact "APPROVE TOKEN" / "DENY TOKEN" messages are already handled above
        # and never reach this point, so there is no double-resolution risk.
        if self._gate is not None and prefs.get("mode", "conversational") == "conversational":
            pending_token = self._gate.get_pending_token_for_session(msg.session_id)
            if pending_token:
                if _CONV_APPROVE_RE.match(text):
                    synthetic = InboundMessage(
                        sender=msg.sender,
                        text=f"APPROVE {pending_token}",
                        session_id=msg.session_id,
                        timestamp=msg.timestamp,
                    )
                    await self._router.handle_message(synthetic)
                    return
                if _CONV_DENY_RE.match(text):
                    synthetic = InboundMessage(
                        sender=msg.sender,
                        text=f"DENY {pending_token}",
                        session_id=msg.session_id,
                        timestamp=msg.timestamp,
                    )
                    await self._router.handle_message(synthetic)
                    return

        # ── Workspace retry: user acknowledged folder creation ──────────
        # This must come BEFORE the greeted/awaiting_workspace checks so
        # that a retry signal always resolves the pending task.
        pending_retry = prefs.get("pending_workspace_retry")
        if pending_retry:
            # User may have sent a corrected path or just said "done"
            new_workspace_m = _PATH_ONLY_RE.match(text)
            if new_workspace_m:
                await self._try_workspace_retry(
                    msg, pending_retry, workspace_override=new_workspace_m.group(1)
                )
                return
            if _RETRY_RE.match(text):
                await self._try_workspace_retry(msg, pending_retry)
                return
            # Not a retry signal — clear pending state and continue
            self._prefs.update(msg.sender, pending_workspace_retry=None)
            prefs = self._prefs.get(msg.sender)

        # ── New user: greet and ask for default workspace ───────────────
        if not prefs.get("greeted"):
            # Compute initial prefs snapshot for the greeting (mode is about to be set)
            initial_prefs = dict(prefs)
            initial_prefs.setdefault("mode", "conversational")
            self._prefs.update(
                msg.sender,
                greeted=True,
                awaiting_workspace=True,
                pending_task=text,
                mode="conversational",
            )
            await self._send(msg.sender, _build_welcome_message(initial_prefs))
            return

        # ── Awaiting workspace response ─────────────────────────────────
        if prefs.get("awaiting_workspace"):
            await self._handle_workspace_response(msg, prefs, text)
            return

        # ── Structured mode: pass straight through ──────────────────────
        if prefs.get("mode") == "structured":
            await self._router.handle_message(msg)
            return

        # ── Conversational mode: fast-path or LLM intent parse ─────────
        await self._handle_conversational(msg, prefs)

    # ------------------------------------------------------------------
    # Workspace response handler
    # ------------------------------------------------------------------

    async def _handle_workspace_response(self, msg: InboundMessage, prefs: dict, text: str) -> None:
        """
        User is responding to 'what's your workspace?' question.
        Validate, save, clear the pending flag, re-queue any pending task.
        """
        workspace = text.strip()
        pending_task = prefs.get("pending_task")

        # Pre-validate the path before accepting it
        valid, err = self._validate_workspace(workspace)
        if not valid:
            await self._send(
                msg.sender,
                f"I can't find that path: `{err}`\n"
                "Check the path and try again, or send a GitHub URL to clone.",
            )
            # Keep awaiting_workspace=True so the user can try again
            return

        self._prefs.update(
            msg.sender,
            default_workspace=workspace,
            awaiting_workspace=False,
            pending_task=None,
        )
        self._prefs.add_recent_workspace(msg.sender, workspace)

        await self._send(msg.sender, f"Got it — I'll use {workspace} as your default workspace.")

        if pending_task:
            # Re-queue the original task now that we have a workspace
            modified = InboundMessage(
                sender=msg.sender,
                text=f"repo: {workspace}  {pending_task}",
                session_id=msg.session_id,
                timestamp=msg.timestamp,
            )
            await self._router.handle_message(modified)

    # ------------------------------------------------------------------
    # Conversational mode: fast-path + LLM-based intent parsing
    # ------------------------------------------------------------------

    async def _handle_conversational(self, msg: InboundMessage, prefs: dict) -> None:
        """
        Handle a message in conversational mode.

        Fast-path: if the message contains a recognizable path or URL, parse
        workspace and task deterministically — no LLM call needed. Pre-validate
        the workspace before routing.

        Fallback: call the inbound LLM to classify the user's intent.
        """
        text = msg.text.strip()

        # ── Fast-path: structured message with explicit path ────────────
        workspace, task_text = _fast_parse_workspace(text)
        if workspace is not None:
            if not task_text:
                # Bare path with no task — save as default workspace
                valid, err = self._validate_workspace(workspace)
                if not valid:
                    await self._send(
                        msg.sender,
                        f"I can't find that path: `{err}`\nCheck the path and try again.",
                    )
                    return
                self._prefs.update(msg.sender, default_workspace=workspace)
                self._prefs.add_recent_workspace(msg.sender, workspace)
                await self._send(
                    msg.sender,
                    f"Got it — I'll use {workspace} as your default workspace. What should I work on?",
                )
                return

            # Path + task: pre-validate before sending to router
            valid, err = self._validate_workspace(workspace)
            if not valid:
                self._prefs.update(
                    msg.sender,
                    pending_workspace_retry={
                        "workspace": workspace,
                        "task": task_text,
                    },
                )
                await self._send(
                    msg.sender,
                    f"I can't find that folder: `{err}`\n"
                    "Create it and say 'done' — I'll remember the task and pick up from there.",
                )
                return

            # Valid workspace → save and route directly (no LLM)
            self._prefs.update(msg.sender, default_workspace=workspace)
            self._prefs.add_recent_workspace(msg.sender, workspace)
            routed_text = f"repo: {workspace}  {task_text}"
            modified = InboundMessage(
                sender=msg.sender,
                text=routed_text,
                session_id=msg.session_id,
                timestamp=msg.timestamp,
            )
            await self._router.handle_message(modified)
            return

        # ── LLM path: genuinely conversational message ──────────────────
        result = await self._parse_intent(text, prefs)

        if result is None:
            # LLM failed — fall back to passing through unchanged
            logger.warning("CCL inbound LLM failed for sender %s — passing through", msg.sender)
            await self._router.handle_message(msg)
            return

        action = result.get("action", "task")

        # ── direct_reply: CCL answers without running agents ────────────
        if action == "direct_reply":
            reply = (
                result.get("reply")
                or "I'm not sure how to help with that. Try sending a coding task."
            )
            await self._send(msg.sender, reply)
            return

        # ── mode_switch (caught by LLM but missed by fast-path regex) ───
        if action == "mode_switch":
            new_mode = result.get("new_mode", "conversational")
            self._prefs.update(msg.sender, mode=new_mode)
            reply = result.get("reply") or f"Switched to {new_mode} mode."
            await self._send(msg.sender, reply)
            return

        # ── set_workspace: remember a new default workspace ─────────────
        if action == "set_workspace":
            workspace = result.get("workspace")
            if workspace:
                valid, err = self._validate_workspace(workspace)
                if not valid:
                    await self._send(
                        msg.sender,
                        f"I can't find that path: `{err}`\nCheck the path and try again.",
                    )
                    return
                self._prefs.update(msg.sender, default_workspace=workspace)
                self._prefs.add_recent_workspace(msg.sender, workspace)
            reply = result.get("reply") or (
                f"Saved {workspace} as your default workspace."
                if workspace
                else "I didn't catch a workspace path in that message."
            )
            await self._send(msg.sender, reply)
            return

        # ── workspace_response: user sent path in response to question ──
        if action == "workspace_response":
            workspace = result.get("workspace") or text.strip()
            valid, err = self._validate_workspace(workspace)
            if not valid:
                await self._send(
                    msg.sender, f"I can't find that path: `{err}`\nTry a different path."
                )
                return
            self._prefs.update(
                msg.sender,
                default_workspace=workspace,
                awaiting_workspace=False,
                pending_task=None,
            )
            self._prefs.add_recent_workspace(msg.sender, workspace)
            reply = result.get("reply") or f"Got it — using {workspace}."
            await self._send(msg.sender, reply)
            return

        # ── task: route to router with workspace prefix if available ─────
        task_text = result.get("task_text") or msg.text
        workspace = result.get("workspace")

        if result.get("save_workspace") and workspace:
            valid, err = self._validate_workspace(workspace)
            if valid:
                self._prefs.update(msg.sender, default_workspace=workspace)
                self._prefs.add_recent_workspace(msg.sender, workspace)
            else:
                workspace = None  # Don't use invalid workspace

        if workspace:
            routed_text = f"repo: {workspace}  {task_text}"
        else:
            routed_text = task_text

        modified = InboundMessage(
            sender=msg.sender,
            text=routed_text,
            session_id=msg.session_id,
            timestamp=msg.timestamp,
        )
        await self._router.handle_message(modified)

    # ------------------------------------------------------------------
    # Workspace retry handler
    # ------------------------------------------------------------------

    async def _try_workspace_retry(
        self,
        msg: InboundMessage,
        retry_info: dict,
        workspace_override: str | None = None,
    ) -> None:
        """
        Re-attempt a task that previously failed due to a missing workspace.

        If workspace_override is given (user sent a corrected path), use that
        instead of the original workspace. Re-validates before routing.
        """
        workspace = workspace_override or retry_info.get("workspace", "")
        task = retry_info.get("task", "")

        valid, err = self._validate_workspace(workspace)
        if not valid:
            # Still doesn't exist — update retry state and wait
            self._prefs.update(
                msg.sender,
                pending_workspace_retry={
                    "workspace": workspace,
                    "task": task,
                },
            )
            await self._send(
                msg.sender,
                f"Still can't find `{err}`. Once it's there, say 'done' and I'll pick up the task.",
            )
            return

        # Clear retry state
        self._prefs.update(msg.sender, pending_workspace_retry=None)
        if workspace:
            self._prefs.update(msg.sender, default_workspace=workspace)
            self._prefs.add_recent_workspace(msg.sender, workspace)

        await self._send(msg.sender, f"Found it — setting up workspace at `{workspace}`...")

        if task:
            routed_text = f"repo: {workspace}  {task}"
            modified = InboundMessage(
                sender=msg.sender,
                text=routed_text,
                session_id=msg.session_id,
                timestamp=msg.timestamp,
            )
            await self._router.handle_message(modified)
        else:
            await self._send(msg.sender, "Workspace ready. What task should I work on?")

    # ------------------------------------------------------------------
    # Workspace validation
    # ------------------------------------------------------------------

    def _validate_workspace(self, workspace: str) -> tuple[bool, str]:
        """
        Validate a workspace path or URL.

        Returns (is_valid, error_detail).
        - URLs are always accepted here (clone failure comes later with clear error).
        - Local paths must exist and be directories.
        """
        if not workspace:
            return False, "(empty path)"
        if _is_url(workspace):
            return True, ""
        try:
            p = Path(workspace).expanduser().resolve()
        except Exception as exc:
            return False, str(exc)
        if not p.exists():
            return False, str(p)
        if not p.is_dir():
            return False, f"{p} (not a directory)"
        return True, ""

    # ------------------------------------------------------------------
    # LLM call for inbound intent parsing
    # ------------------------------------------------------------------

    async def _parse_intent(self, text: str, prefs: dict) -> dict | None:
        """
        Call the inbound LLM to classify the user's message.
        Returns a parsed dict or None on failure.
        Only called for genuinely conversational messages — structured inputs
        (paths, URLs) are handled by the fast-path before this point.
        """
        if not _INBOUND_SYSTEM:
            return None

        # Build a context block the LLM can use to personalise its response
        prefs_summary = json.dumps(
            {
                "default_workspace": prefs.get("default_workspace"),
                "recent_workspaces": prefs.get("recent_workspaces", []),
                "mode": prefs.get("mode", "conversational"),
                "awaiting_workspace": prefs.get("awaiting_workspace", False),
            },
            ensure_ascii=False,
        )

        user_content = f"User preferences: {prefs_summary}\n\nUser message: {text}"

        try:
            raw = await asyncio.to_thread(_call_llm, _INBOUND_SYSTEM, user_content, 512)
            parsed = json.loads(_strip_fence(raw))
            if isinstance(parsed, dict):
                return parsed
            logger.warning("CCL inbound LLM returned non-dict: %r", raw[:200])
            return None
        except json.JSONDecodeError as exc:
            logger.warning("CCL inbound LLM returned invalid JSON (%s): %r", exc, raw[:200])
            return None
        except Exception as exc:
            logger.warning("CCL inbound LLM call failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _send(self, sender: str, text: str) -> None:
        """Send a message directly to the user (bypasses outbound humanizer)."""
        await self._conv_client._inner.send_message(text, to=sender)
