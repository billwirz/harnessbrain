"""
Unit tests for orchestrator/task_planner.py.

TaskPlanner.plan() is tested with mocked providers — no real API calls.
_extract_json() is tested directly as a pure function.
"""

import json

from orchestrator.task_planner import TaskPlanner, _extract_json
from providers.base import ProviderResponse

# ---------------------------------------------------------------------------
# _extract_json
# ---------------------------------------------------------------------------


class TestExtractJson:
    def test_plain_json_passthrough(self):
        raw = '[{"agent": "feature", "description": "x", "depends_on": []}]'
        assert _extract_json(raw) == raw

    def test_strips_json_fence(self):
        raw = '```json\n[{"agent": "feature"}]\n```'
        assert _extract_json(raw) == '[{"agent": "feature"}]'

    def test_strips_plain_fence(self):
        raw = '```\n[{"agent": "test"}]\n```'
        assert _extract_json(raw) == '[{"agent": "test"}]'

    def test_strips_leading_prose(self):
        raw = 'Sure, here is the plan:\n[{"agent": "feature"}]'
        result = _extract_json(raw)
        assert result.startswith("[")
        assert json.loads(result)  # must still be valid JSON

    def test_whitespace_stripped(self):
        raw = '  \n  [{"agent": "review"}]  \n  '
        result = _extract_json(raw)
        assert result.startswith("[")


# ---------------------------------------------------------------------------
# TaskPlanner.plan() — provider mocking
# ---------------------------------------------------------------------------


def _fake_response(tasks: list) -> ProviderResponse:
    return ProviderResponse(stop_reason="end_turn", text=json.dumps(tasks))


class FakePlannerProvider:
    name = "fake"

    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.calls = 0

    def complete(self, **kwargs):
        self.calls += 1
        if self._exc:
            raise self._exc
        return self._response


class TestTaskPlanner:
    def _planner(self):
        return TaskPlanner()

    def test_returns_tasks_on_success(self, monkeypatch):
        tasks = [
            {"agent": "feature", "description": "Write add()", "depends_on": []},
            {"agent": "test", "description": "Test add()", "depends_on": ["feature"]},
        ]
        provider = FakePlannerProvider(response=_fake_response(tasks))
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: provider,
        )
        result = self._planner().plan("Write add()")
        assert len(result) == 2
        assert result[0]["agent"] == "feature"
        assert result[1]["agent"] == "test"

    def test_falls_back_to_second_provider(self, monkeypatch):
        tasks = [{"agent": "feature", "description": "x", "depends_on": []}]
        providers = [
            FakePlannerProvider(exc=RuntimeError("provider 1 failed")),
            FakePlannerProvider(response=_fake_response(tasks)),
        ]
        it = iter(providers)
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: next(it),
        )
        result = self._planner().plan("Do something")
        assert result[0]["agent"] == "feature"
        assert providers[0].calls == 1
        assert providers[1].calls == 1

    def test_all_providers_fail_returns_single_feature_task(self, monkeypatch):
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: FakePlannerProvider(exc=RuntimeError("all broken")),
        )
        result = self._planner().plan("Build something")
        assert len(result) == 1
        assert result[0]["agent"] == "feature"
        assert result[0]["description"] == "Build something"

    def test_phase1_filters_devops(self, monkeypatch):
        tasks = [
            {"agent": "feature", "description": "x", "depends_on": []},
            {"agent": "devops", "description": "deploy", "depends_on": ["feature"]},
        ]
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: FakePlannerProvider(response=_fake_response(tasks)),
        )
        result = self._planner().plan("x", phase=1)
        assert all(t["agent"] != "devops" for t in result)

    def test_phase2_includes_devops(self, monkeypatch):
        tasks = [
            {"agent": "feature", "description": "x", "depends_on": []},
            {"agent": "devops", "description": "deploy", "depends_on": ["feature"]},
        ]
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: FakePlannerProvider(response=_fake_response(tasks)),
        )
        result = self._planner().plan("x", phase=2)
        assert any(t["agent"] == "devops" for t in result)

    def test_handles_fenced_json_response(self, monkeypatch):
        tasks = [{"agent": "review", "description": "check it", "depends_on": []}]
        fenced = f"```json\n{json.dumps(tasks)}\n```"
        provider = FakePlannerProvider(
            response=ProviderResponse(stop_reason="end_turn", text=fenced)
        )
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: provider,
        )
        result = self._planner().plan("Review code")
        assert result[0]["agent"] == "review"

    def test_empty_response_falls_through_to_next_provider(self, monkeypatch):
        tasks = [{"agent": "feature", "description": "x", "depends_on": []}]
        providers = [
            FakePlannerProvider(response=ProviderResponse(stop_reason="end_turn", text="")),
            FakePlannerProvider(response=_fake_response(tasks)),
        ]
        it = iter(providers)
        monkeypatch.setattr(
            "orchestrator.task_planner.get_provider",
            lambda name: next(it),
        )
        result = self._planner().plan("Do something")
        assert result[0]["agent"] == "feature"
        # First provider was tried (got empty), second succeeded
        assert providers[0].calls == 1
        assert providers[1].calls == 1
