"""
orchestrator/approval_gate.py

Human-in-the-loop approval gate.

Flow:
1. agent_runner calls request_approval(agent, tool, input, session_id)
2. Gate generates an 8-char token, sends an approval request to Telegram
3. Suspends via asyncio.Future until the user replies APPROVE/DENY
4. bridge/router.py calls resolve_approval(token, approved) when reply arrives
5. Future resolves; agent_runner proceeds or aborts accordingly
"""

import asyncio
import logging
import os
import uuid

logger = logging.getLogger(__name__)

APPROVAL_TIMEOUT = int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "1800"))


class ApprovalGate:
    def __init__(self, whatsapp_client=None, state_store=None):
        # whatsapp_client injected at runtime to avoid circular imports
        self._whatsapp = whatsapp_client
        self._state_store = state_store
        self._pending: dict[str, asyncio.Future] = {}
        self._metadata: dict[str, dict] = {}

    def set_whatsapp_client(self, client):
        self._whatsapp = client

    async def request_approval(
        self,
        agent: str,
        tool: str,
        tool_input: dict,
        session_id: str,
    ) -> bool:
        token = uuid.uuid4().hex[:8].upper()
        detail_str = str(tool_input)[:300]
        msg = (
            f"APPROVAL NEEDED\n"
            f"Session: {session_id}\n"
            f"Agent:   {agent}\n"
            f"Action:  {tool}\n"
            f"Detail:  {detail_str}\n\n"
            f"Reply:   APPROVE {token}\n"
            f"      or DENY {token}"
        )

        if self._whatsapp:
            await self._whatsapp.send_message(msg)
        else:
            logger.warning("No Telegram client — approval request printed to log only")
            logger.info("APPROVAL REQUEST: %s", msg)

        self._metadata[token] = {
            "agent": agent,
            "tool": tool,
            "tool_input": tool_input,
            "session_id": session_id,
            "message": msg,
        }
        if self._state_store:
            self._state_store.set(session_id, f"pending_approval_{token}", self._metadata[token])

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[token] = future

        try:
            result = await asyncio.wait_for(asyncio.shield(future), timeout=APPROVAL_TIMEOUT)
            return result
        except asyncio.TimeoutError:
            logger.warning("Approval timeout for token %s (agent=%s, tool=%s)", token, agent, tool)
            self._pending.pop(token, None)
            if self._whatsapp:
                await self._whatsapp.send_message(
                    f"TIMEOUT: {agent}/{tool} was aborted (no response to {token})"
                )
            return False

    def resolve_approval(self, token: str, approved: bool):
        """Called by bridge/router.py when the user replies APPROVE/DENY."""
        future = self._pending.pop(token, None)
        if future and not future.done():
            future.set_result(approved)
            logger.info("Approval resolved: token=%s approved=%s", token, approved)
        else:
            logger.warning("Unknown or already-resolved approval token: %s", token)
        meta = self._metadata.pop(token, None)
        if meta and self._state_store:
            self._state_store.set(meta["session_id"], f"pending_approval_{token}", None)

    def get_pending_token_for_session(self, session_id: str) -> str | None:
        """
        Return the first unresolved approval token for *session_id*, or None.

        Used by ConversationalLayer so conversational mode users don't have to
        copy-paste the token — any friendly approval phrase resolves it.
        """
        for token, meta in self._metadata.items():
            if meta.get("session_id") == session_id and token in self._pending:
                return token
        return None
