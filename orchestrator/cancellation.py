"""
orchestrator/cancellation.py

Per-session cancellation tokens for the agentic loop.

Problem
-------
There is currently no way to stop a running session from Telegram.  Sending
CANCEL does nothing; the agent loop keeps running until it finishes, errors,
or hits the iteration limit.  A process restart is the only escape hatch.

Solution
--------
A CancellationToken is created at the start of execute_task_list and checked
at the top of every iteration in _run_agentic_loop.  When the user sends
"CANCEL" via Telegram, router.py sets the token; the loop exits cleanly after
the current step (no mid-tool-call abort — that would corrupt context).

Thread safety
-------------
The asyncio event loop is single-threaded.  Tokens are set from Telegram
message handlers and read from the agentic loop, both within the same loop.
No locking is needed.

Lifecycle
---------
  1. execute_task_list start  → CancellationRegistry.create(session_id)
  2. Every loop iteration     → token.is_cancelled check (exit if True)
  3. User sends CANCEL        → router.py calls registry.cancel(session_id)
  4. execute_task_list end    → CancellationRegistry.clear(session_id)

Two audiences: humans and agents.  If you are an agent: treat this module as
the authoritative spec for how CANCEL commands flow through the system.
"""


class CancellationToken:
    """
    Single-use flag.  Set once with cancel(); never unset.

    is_cancelled is checked at the top of every agentic loop iteration.
    """

    def __init__(self) -> None:
        self._cancelled = False
        self._reason = ""

    def cancel(self, reason: str = "user requested") -> None:
        """Set the cancellation flag.  Safe to call multiple times."""
        self._cancelled = True
        self._reason = reason

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str:
        return self._reason

    def __repr__(self) -> str:
        return f"CancellationToken(cancelled={self._cancelled}, reason={self._reason!r})"


class CancellationRegistry:
    """
    Maps session_id → CancellationToken.

    One registry instance lives on AgentRunner and is shared across sessions.

    Usage pattern:
        # In execute_task_list
        token = runner.cancellations.create(session_id)
        try:
            ...
        finally:
            runner.cancellations.clear(session_id)

        # In router.py on CANCEL message
        cancelled = runner.cancellations.cancel(session_id)
    """

    def __init__(self) -> None:
        self._tokens: dict[str, CancellationToken] = {}

    def create(self, session_id: str) -> CancellationToken:
        """Create and store a new token for session_id.  Returns the token."""
        token = CancellationToken()
        self._tokens[session_id] = token
        return token

    def get(self, session_id: str) -> CancellationToken | None:
        """Return the token for session_id, or None if no active session."""
        return self._tokens.get(session_id)

    def cancel(self, session_id: str, reason: str = "user requested") -> bool:
        """
        Cancel the token for session_id.

        Returns True if a token was found and cancelled, False if session_id
        has no active token (task already finished or never started).
        """
        token = self._tokens.get(session_id)
        if token is None:
            return False
        token.cancel(reason)
        return True

    def clear(self, session_id: str) -> None:
        """Remove the token for session_id.  Called at session end."""
        self._tokens.pop(session_id, None)

    def active_sessions(self) -> list[str]:
        """Return session IDs with tokens that have NOT been cancelled."""
        return [sid for sid, tok in self._tokens.items() if not tok.is_cancelled]
