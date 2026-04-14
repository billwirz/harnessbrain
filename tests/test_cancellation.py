"""
Tests for orchestrator/cancellation.py and the CANCEL flow in router.py.
"""

import pytest

from orchestrator.cancellation import CancellationRegistry, CancellationToken

# ---------------------------------------------------------------------------
# CancellationToken
# ---------------------------------------------------------------------------


class TestCancellationToken:
    def test_initially_not_cancelled(self):
        t = CancellationToken()
        assert not t.is_cancelled
        assert t.reason == ""

    def test_cancel_sets_flag(self):
        t = CancellationToken()
        t.cancel()
        assert t.is_cancelled

    def test_cancel_stores_reason(self):
        t = CancellationToken()
        t.cancel("test reason")
        assert t.reason == "test reason"

    def test_cancel_default_reason(self):
        t = CancellationToken()
        t.cancel()
        assert "user" in t.reason.lower()

    def test_cancel_is_idempotent(self):
        t = CancellationToken()
        t.cancel("first")
        t.cancel("second")
        # First reason wins (or last — just verify no crash and flag stays set)
        assert t.is_cancelled

    def test_repr_shows_state(self):
        t = CancellationToken()
        r = repr(t)
        assert "False" in r
        t.cancel("test")
        r = repr(t)
        assert "True" in r
        assert "test" in r


# ---------------------------------------------------------------------------
# CancellationRegistry
# ---------------------------------------------------------------------------


class TestCancellationRegistry:
    def test_create_returns_token(self):
        reg = CancellationRegistry()
        token = reg.create("sess1")
        assert isinstance(token, CancellationToken)
        assert not token.is_cancelled

    def test_get_returns_same_token(self):
        reg = CancellationRegistry()
        t1 = reg.create("sess1")
        t2 = reg.get("sess1")
        assert t1 is t2

    def test_get_unknown_session_returns_none(self):
        reg = CancellationRegistry()
        assert reg.get("nonexistent") is None

    def test_cancel_known_session(self):
        reg = CancellationRegistry()
        token = reg.create("sess1")
        result = reg.cancel("sess1")
        assert result is True
        assert token.is_cancelled

    def test_cancel_unknown_session_returns_false(self):
        reg = CancellationRegistry()
        result = reg.cancel("nonexistent")
        assert result is False

    def test_clear_removes_token(self):
        reg = CancellationRegistry()
        reg.create("sess1")
        reg.clear("sess1")
        assert reg.get("sess1") is None

    def test_clear_nonexistent_is_safe(self):
        reg = CancellationRegistry()
        reg.clear("nonexistent")  # should not raise

    def test_active_sessions_excludes_cancelled(self):
        reg = CancellationRegistry()
        reg.create("sess1")
        reg.create("sess2")
        reg.cancel("sess1")
        active = reg.active_sessions()
        assert "sess1" not in active
        assert "sess2" in active

    def test_multiple_sessions_independent(self):
        reg = CancellationRegistry()
        t1 = reg.create("sess1")
        t2 = reg.create("sess2")
        reg.cancel("sess1")
        assert t1.is_cancelled
        assert not t2.is_cancelled


# ---------------------------------------------------------------------------
# Integration: router CANCEL command
# ---------------------------------------------------------------------------


class TestRouterCancelCommand:
    """Test that the router correctly handles a CANCEL message."""

    @pytest.mark.asyncio
    async def test_cancel_active_session(self):
        from unittest.mock import MagicMock

        from bridge.router import Router
        from bridge.schemas import InboundMessage

        # Build a minimal mock runner with a cancellation registry
        runner = MagicMock()
        runner.cancellations = CancellationRegistry()
        runner.gate = MagicMock()
        runner.gate.resolve_approval = MagicMock()

        planner = MagicMock()

        sent_messages = []

        class FakeClient:
            async def send_message(self, text, to=None, media_path=None):
                sent_messages.append(text)

        router = Router(runner=runner, planner=planner, telegram_client=FakeClient())
        # Bypass allowlist so any sender is accepted
        router.policy.is_allowed = lambda msg: True

        # Create an active session token
        runner.cancellations.create("sender123")

        msg = InboundMessage(
            sender="sender123", text="CANCEL", session_id="sender123", timestamp=1.0
        )
        await router.handle_message(msg)

        assert runner.cancellations.get("sender123").is_cancelled
        assert any("cancel" in m.lower() for m in sent_messages)

    @pytest.mark.asyncio
    async def test_cancel_no_active_session(self):
        from unittest.mock import MagicMock

        from bridge.router import Router
        from bridge.schemas import InboundMessage

        runner = MagicMock()
        runner.cancellations = CancellationRegistry()
        runner.gate = MagicMock()
        runner.gate.resolve_approval = MagicMock()

        sent_messages = []

        class FakeClient:
            async def send_message(self, text, to=None, media_path=None):
                sent_messages.append(text)

        router = Router(runner=runner, planner=MagicMock(), telegram_client=FakeClient())
        router.policy.is_allowed = lambda msg: True

        msg = InboundMessage(
            sender="sender456", text="CANCEL", session_id="sender456", timestamp=1.0
        )
        await router.handle_message(msg)

        # Should reply "no active task"
        assert any("no active" in m.lower() for m in sent_messages)


# ---------------------------------------------------------------------------
# Integration: agentic loop respects token
# ---------------------------------------------------------------------------


class TestAgentLoopCancellation:
    """Verify the agentic loop exits cleanly when a token is set."""

    @pytest.mark.asyncio
    async def test_loop_exits_on_cancelled_token(self):
        """
        When a token is already cancelled before the loop starts, the first
        iteration should immediately return status='cancelled'.
        """
        from unittest.mock import MagicMock, patch

        from orchestrator.agent_runner import AgentRunner
        from orchestrator.approval_gate import ApprovalGate
        from orchestrator.cancellation import CancellationToken
        from orchestrator.context_manager import AgentContext
        from orchestrator.state_store import StateStore

        state = StateStore()
        gate = MagicMock(spec=ApprovalGate)
        gate._whatsapp = None

        runner = AgentRunner(state_store=state, approval_gate=gate)

        context = AgentContext(session_id="test", agent_name="feature")
        context.add_user_message("do something")

        token = CancellationToken()
        token.cancel("test cancellation")

        # Patch get_provider AND _complete_with_retry so we never hit the network
        mock_provider = MagicMock()
        with (
            patch("orchestrator.agent_runner.get_provider", return_value=mock_provider),
            patch("orchestrator.agent_runner._complete_with_retry") as mock_complete,
        ):
            mock_complete.return_value = MagicMock(
                stop_reason="end_turn", text="done", tool_calls=[]
            )
            result = await runner._run_agentic_loop(
                agent_name="feature",
                agent_config={"max_iterations": 20, "max_tokens": 100, "temperature": 0.0},
                context=context,
                provider_name="openrouter",
                model="test/model",
                system_prompt="you are a test agent",
                tool_schemas=[],
                tool_call_log=[],
                session_id="test",
                cancel_token=token,
            )

        # Should have returned immediately without calling the provider
        assert result["status"] == "cancelled"
        assert "cancelled" in result["output"].lower()
        mock_complete.assert_not_called()
