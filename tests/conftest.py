"""Shared pytest fixtures available to all tests."""

import pytest

from bridge.mock_telegram import MockTelegramClient
from orchestrator.approval_gate import ApprovalGate
from providers.base import (
    ProviderTokenLimitError,
)

# ---------------------------------------------------------------------------
# Fake LLM providers
# ---------------------------------------------------------------------------


class FakeProvider:
    """
    Replays a scripted list of ProviderResponse objects in order.
    Raises ValueError if the script is exhausted unexpectedly.
    Records every call in .calls for post-test assertions.
    """

    name = "fake"

    def __init__(self, responses: list):
        self._queue = list(responses)
        self.calls: list = []

    def complete(self, model, system, messages, tools, max_tokens=8192, temperature=0.2):
        self.calls.append({"model": model, "n_messages": len(messages)})
        if not self._queue:
            raise ValueError("FakeProvider script exhausted — add more ProviderResponse entries")
        return self._queue.pop(0)


class FailingProvider:
    """
    Always raises on complete(). Used to exercise fallback chain logic.
    Default: ProviderTokenLimitError. Pass exc_class=ProviderRateLimitError to test
    rate-limit retries.
    """

    name = "failing"

    def __init__(self, exc_class=ProviderTokenLimitError, msg="context too long"):
        self._exc_class = exc_class
        self._msg = msg

    def complete(self, **_):
        raise self._exc_class(self._msg)


# ---------------------------------------------------------------------------
# Auto-approval gate
# ---------------------------------------------------------------------------


class AutoApprovalGate(ApprovalGate):
    """
    Instantly approves/denies without suspending on an asyncio.Future.
    Tools in deny_tools are denied; all others are approved immediately.
    Records every request in .requests for assertions.
    """

    def __init__(self, deny_tools=None, state_store=None):
        super().__init__(state_store=state_store)
        self.deny_tools = (
            deny_tools if deny_tools is not None else {"git_commit", "git_push", "aws_deploy"}
        )
        self.requests: list = []

    async def request_approval(self, agent, tool, tool_input, session_id):
        self.requests.append({"agent": agent, "tool": tool, "tool_input": tool_input})
        return tool not in self.deny_tools


# ---------------------------------------------------------------------------
# Provider factory helper
# ---------------------------------------------------------------------------


def make_provider_factory(*providers):
    """
    Returns a get_provider() replacement that hands each successive call
    the next provider from the list.  Providers can be FakeProvider,
    FailingProvider, or any object with a .complete() method.

    Usage:
        monkeypatch.setattr(
            "orchestrator.agent_runner.get_provider",
            make_provider_factory(FakeProvider(script1), FakeProvider(script2))
        )
    """
    it = iter(providers)

    def factory(name):
        return next(it)

    return factory


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_telegram_client():
    """A fresh MockTelegramClient. Inspect .sent_messages after the fact."""
    return MockTelegramClient()


@pytest.fixture
def mocked_tools(tmp_path, monkeypatch):
    """
    Replaces side-effecting TOOL_REGISTRY entries with safe fakes:
      - write_file   → records writes in returned dict, no filesystem side effects
      - take_screenshot → writes a minimal PNG to tmp_path, no Playwright needed
      - git_commit   → no-op returning fake success
      - git_push     → no-op returning fake success
      - delete_file  → no-op returning fake success

    Returns {"written": {path: content}, "screenshots": [path, ...]}.
    monkeypatch restores originals automatically after each test.
    """
    from tools import TOOL_REGISTRY

    written: dict = {}
    screenshots: list = []

    async def fake_write_file(path, content):
        written[path] = content
        return {"status": "written", "path": path}

    async def fake_take_screenshot(url, output_path=None, **kwargs):
        png = tmp_path / "screenshot.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n")  # minimal valid PNG header
        screenshots.append(str(png))
        return {"path": str(png), "url": url, "status": "ok"}

    async def fake_git_commit(message, **kwargs):
        return {"stdout": f"[fake commit] {message}", "stderr": "", "returncode": 0}

    async def fake_git_push(branch="main", **kwargs):
        return {"stdout": "fake push ok", "stderr": "", "returncode": 0}

    async def fake_delete_file(path):
        return {"status": "deleted", "path": path}

    monkeypatch.setitem(TOOL_REGISTRY, "write_file", fake_write_file)
    monkeypatch.setitem(TOOL_REGISTRY, "take_screenshot", fake_take_screenshot)
    monkeypatch.setitem(TOOL_REGISTRY, "git_commit", fake_git_commit)
    monkeypatch.setitem(TOOL_REGISTRY, "git_push", fake_git_push)
    monkeypatch.setitem(TOOL_REGISTRY, "delete_file", fake_delete_file)

    return {"written": written, "screenshots": screenshots}


@pytest.fixture
def e2e_runner(tmp_path, monkeypatch):
    """
    Returns a factory that builds an AgentRunner wired for E2E tests:
      - StateStore persists to tmp_path (never touches runtime/agent_state.json)
      - INTER_ITERATION_DELAY = 0  (no 0.5s sleeps per iteration)
      - RATE_LIMIT_BACKOFF = [0,0,0]  (no waits on rate-limit retries)
      - AutoApprovalGate by default (override with gate=...)

    Call the returned factory to get the runner:
        runner = e2e_runner()
        runner = e2e_runner(gate=my_custom_gate)
    """
    import orchestrator.agent_runner as ar_mod
    import orchestrator.state_store as ss_mod

    monkeypatch.setattr(ss_mod, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(ar_mod, "INTER_ITERATION_DELAY", 0)
    monkeypatch.setattr(ar_mod, "RATE_LIMIT_BACKOFF", [0, 0, 0])
    # Pin to paid profile so e2e tests always get a deterministic 3-entry chain
    # regardless of what the free profile contains. Tests check fallback MECHANICS,
    # not which specific free models are configured.
    monkeypatch.setenv("MODEL_PROFILE", "paid")
    # Disable the architect pre-planning agent in tests — it consumes provider
    # slots from the mock factory, breaking fallback mechanics tests.
    monkeypatch.setenv("ARCHITECT_ENABLED", "0")

    from orchestrator.agent_runner import AgentRunner
    from orchestrator.state_store import StateStore

    def make(gate=None):
        state = StateStore()
        if gate is None:
            gate = AutoApprovalGate(state_store=state)
        return AgentRunner(state_store=state, approval_gate=gate)

    return make
