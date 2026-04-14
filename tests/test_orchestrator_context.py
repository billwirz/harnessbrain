"""Tests for orchestrator/context_manager.py."""

from orchestrator.context_manager import ContextManager
from providers.base import ToolUseBlock


def test_creates_isolated_contexts():
    cm = ContextManager()
    ctx1 = cm.get_or_create("sess1", "feature")
    ctx2 = cm.get_or_create("sess2", "feature")
    ctx1.add_user_message("task A")
    assert len(ctx2.messages) == 0


def test_same_session_same_agent_returns_same_context():
    cm = ContextManager()
    ctx1 = cm.get_or_create("sess", "feature")
    ctx2 = cm.get_or_create("sess", "feature")
    assert ctx1 is ctx2


def test_different_agents_same_session_are_isolated():
    cm = ContextManager()
    ctx_feature = cm.get_or_create("sess", "feature")
    ctx_test = cm.get_or_create("sess", "test")
    ctx_feature.add_user_message("write a function")
    assert len(ctx_test.messages) == 0


def test_add_user_message():
    cm = ContextManager()
    ctx = cm.get_or_create("s", "a")
    ctx.add_user_message("hello")
    assert ctx.messages[-1] == {"role": "user", "content": "hello"}


def test_add_assistant_response_with_tool_calls():
    cm = ContextManager()
    ctx = cm.get_or_create("s", "a")
    tc = ToolUseBlock(id="tc1", name="read_file", input={"path": "foo.py"})
    ctx.add_assistant_response("I'll read the file", [tc])
    msg = ctx.messages[-1]
    assert msg["role"] == "assistant"
    content_types = [b["type"] for b in msg["content"]]
    assert "text" in content_types
    assert "tool_use" in content_types


def test_clear_session():
    cm = ContextManager()
    cm.get_or_create("sess", "feature").add_user_message("task")
    cm.get_or_create("sess", "test").add_user_message("task")
    cm.clear_session("sess")
    # After clearing, new contexts should be empty
    assert len(cm.get_or_create("sess", "feature").messages) == 0


def test_tool_results_stored_as_user_message():
    cm = ContextManager()
    ctx = cm.get_or_create("s", "a")
    ctx.add_tool_results([{"tool_use_id": "tc1", "content": '{"ok": true}'}])
    msg = ctx.messages[-1]
    assert msg["role"] == "user"
    assert msg["content"][0]["type"] == "tool_result"
