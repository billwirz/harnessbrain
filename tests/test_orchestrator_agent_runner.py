"""
Unit tests for orchestrator/agent_runner.py pure functions.

The agentic loop and execute_task_list are covered by test_e2e_pipeline.py
and test_e2e_fallback.py.  This file targets the helper functions that are
fast to test in isolation and form the logical core of the fallback/escalation
system.
"""

from orchestrator.agent_runner import (
    LOOP_DETECTION_THRESHOLD,
    _build_full_chain,
    _detect_tool_loop,
    _parse_verdict,
    _trim_messages_for_api,
)

# ---------------------------------------------------------------------------
# _parse_verdict
# ---------------------------------------------------------------------------


class TestParseVerdict:
    def test_pass_uppercase(self):
        assert _parse_verdict("VERDICT: PASS") == "pass"

    def test_fail_uppercase(self):
        assert _parse_verdict("VERDICT: FAIL") == "fail"

    def test_case_insensitive(self):
        assert _parse_verdict("verdict: pass\nsome trailing text") == "pass"
        assert _parse_verdict("Verdict : FAIL — needs work") == "fail"

    def test_embedded_in_longer_text(self):
        text = "The code has some issues.\nVERDICT: FAIL\nPlease fix the tests."
        assert _parse_verdict(text) == "fail"

    def test_no_verdict_returns_none(self):
        assert _parse_verdict("Looks good to me.") is None
        assert _parse_verdict("") is None
        assert _parse_verdict(None) is None

    def test_pass_takes_precedence_if_first(self):
        # Only the first match is returned
        assert _parse_verdict("VERDICT: PASS\nVERDICT: FAIL") == "pass"


# ---------------------------------------------------------------------------
# _detect_tool_loop
# ---------------------------------------------------------------------------


def _make_tool_use_msg(name, input_dict):
    """Helper: build an assistant message with one tool_use block."""
    return {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "tid",
                "name": name,
                "input": input_dict,
            }
        ],
    }


def _make_tool_result_msg():
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "tid", "content": "ok"}],
    }


class TestDetectToolLoop:
    def test_no_loop_with_few_messages(self):
        msgs = [_make_tool_use_msg("read_file", {"path": "a.py"})]
        assert _detect_tool_loop(msgs) is None

    def test_no_loop_with_different_inputs(self):
        msgs = []
        for i in range(LOOP_DETECTION_THRESHOLD):
            msgs.append(_make_tool_use_msg("read_file", {"path": f"file{i}.py"}))
            msgs.append(_make_tool_result_msg())
        assert _detect_tool_loop(msgs) is None

    def test_detects_loop_at_threshold(self):
        msgs = []
        for _ in range(LOOP_DETECTION_THRESHOLD):
            msgs.append(_make_tool_use_msg("run_shell", {"command": "ls"}))
            msgs.append(_make_tool_result_msg())
        warning = _detect_tool_loop(msgs)
        assert warning is not None
        assert "run_shell" in warning
        assert "LOOP DETECTED" in warning

    def test_no_loop_below_threshold(self):
        msgs = []
        for _ in range(LOOP_DETECTION_THRESHOLD - 1):
            msgs.append(_make_tool_use_msg("run_shell", {"command": "ls"}))
            msgs.append(_make_tool_result_msg())
        assert _detect_tool_loop(msgs) is None

    def test_loop_resets_after_different_call(self):
        """A different tool call in between should break the loop sequence."""
        msgs = []
        for _ in range(LOOP_DETECTION_THRESHOLD - 1):
            msgs.append(_make_tool_use_msg("run_shell", {"command": "ls"}))
            msgs.append(_make_tool_result_msg())
        # Different call interrupts the sequence
        msgs.append(_make_tool_use_msg("read_file", {"path": "x.py"}))
        msgs.append(_make_tool_result_msg())
        # Back to same call — but count resets from the different one
        msgs.append(_make_tool_use_msg("run_shell", {"command": "ls"}))
        msgs.append(_make_tool_result_msg())
        assert _detect_tool_loop(msgs) is None


# ---------------------------------------------------------------------------
# _trim_messages_for_api
# ---------------------------------------------------------------------------


class TestTrimMessagesForApi:
    def _tool_result_msg(self, content):
        return {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "x", "content": content}],
        }

    def test_short_content_unchanged(self):
        msg = self._tool_result_msg("short output")
        result = _trim_messages_for_api([msg])
        assert result[0]["content"][0]["content"] == "short output"

    def test_long_content_truncated(self):
        long_content = "x" * 5000
        msg = self._tool_result_msg(long_content)
        result = _trim_messages_for_api([msg], max_tool_result_chars=100)
        trimmed = result[0]["content"][0]["content"]
        assert len(trimmed) < 5000
        assert "truncated" in trimmed

    def test_original_message_not_mutated(self):
        long_content = "x" * 5000
        msg = self._tool_result_msg(long_content)
        _trim_messages_for_api([msg], max_tool_result_chars=100)
        # Original must be untouched
        assert len(msg["content"][0]["content"]) == 5000

    def test_non_list_content_passthrough(self):
        msg = {"role": "user", "content": "plain string"}
        result = _trim_messages_for_api([msg])
        assert result[0]["content"] == "plain string"

    def test_non_tool_result_blocks_unchanged(self):
        msg = {
            "role": "user",
            "content": [{"type": "text", "text": "x" * 5000}],
        }
        result = _trim_messages_for_api([msg], max_tool_result_chars=100)
        # text blocks are not truncated
        assert result[0]["content"][0]["text"] == "x" * 5000

    def test_multiple_messages_only_long_ones_trimmed(self):
        msgs = [
            self._tool_result_msg("short"),
            self._tool_result_msg("x" * 5000),
        ]
        result = _trim_messages_for_api(msgs, max_tool_result_chars=100)
        assert result[0]["content"][0]["content"] == "short"
        assert "truncated" in result[1]["content"][0]["content"]


# ---------------------------------------------------------------------------
# _build_full_chain
# _build_full_chain(agent_name) delegates to config.models_loader.get_chain().
# These tests verify the integration (not the loader itself — that's in
# test_provider_registry.py).
# ---------------------------------------------------------------------------


class TestBuildFullChain:
    def test_returns_nonempty_list(self, monkeypatch):
        """_build_full_chain always returns a non-empty list for known agents."""
        import config.models_loader as ml

        monkeypatch.setattr(
            ml,
            "get_chain",
            lambda name: [
                "openrouter/qwen/qwen3.6-plus",
                "openrouter/z-ai/glm-5.1",
            ],
        )
        chain = _build_full_chain("feature")
        assert isinstance(chain, list)
        assert len(chain) >= 1

    def test_all_entries_are_strings(self, monkeypatch):
        """Every entry in the chain must be a 'provider/model' string."""
        import config.models_loader as ml

        monkeypatch.setattr(
            ml,
            "get_chain",
            lambda name: [
                "openrouter/qwen/qwen3.6-plus",
                "openrouter/z-ai/glm-5.1",
                "openrouter/google/gemini-3.1-pro-preview",
            ],
        )
        chain = _build_full_chain("feature")
        for entry in chain:
            assert isinstance(entry, str)
            assert "/" in entry

    def test_openrouter_multi_segment_model_preserved(self, monkeypatch):
        """Multi-segment model IDs like 'qwen/qwen3.6-plus' must not be mangled."""
        import config.models_loader as ml

        monkeypatch.setattr(
            ml,
            "get_chain",
            lambda name: [
                "openrouter/qwen/qwen3.6-plus",
            ],
        )
        chain = _build_full_chain("feature")
        assert chain[0] == "openrouter/qwen/qwen3.6-plus"

    def test_forwards_agent_name_to_loader(self, monkeypatch):
        """_build_full_chain must pass the agent name string to get_chain."""
        import config.models_loader as ml

        received = []
        monkeypatch.setattr(
            ml, "get_chain", lambda name: received.append(name) or ["openrouter/a/b"]
        )
        _build_full_chain("test")
        assert received == ["test"]
