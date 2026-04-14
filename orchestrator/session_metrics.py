"""
orchestrator/session_metrics.py

Collects and formats per-session quality metrics for evaluating harness runs.

Captures:
  - Which provider/model each agent actually used (after fallback chain resolved)
  - Iteration count per agent (how many LLM round-trips it took)
  - Tool calls made (names and status)
  - Review verdict (PASS / NEEDS_CHANGES / FAIL / none)
  - Total elapsed time
  - Estimated spend (delta of OpenRouter usage before/after)
  - Files written (artifacts)

Usage:
    tracker = MetricsTracker()
    tracker.start(session_id, task, usage_before)
    # ... run execute_task_list ...
    report = tracker.finish(results, usage_after)
    print(report.summary())
    report.save("runtime/arena_metrics.jsonl")
"""

import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_VERDICT_RE = re.compile(r"VERDICT\s*:\s*(PASS|NEEDS_CHANGES|FAIL)", re.IGNORECASE)


@dataclass
class AgentMetrics:
    status: str
    provider_used: str | None
    model_used: str | None
    iterations: int
    tool_calls: list[str]  # names in order
    tools_denied: list[str]  # tools the gate blocked
    artifacts: list[str]
    output_preview: str  # first 300 chars of agent output


@dataclass
class SessionReport:
    session_id: str
    task: str
    workspace: str
    started_at: float
    duration_s: float
    spend_usd: float  # usage delta (None if unknown)
    agents: dict[str, AgentMetrics]
    verdict: str | None  # from review agent: PASS/NEEDS_CHANGES/FAIL
    files_written: list[str]

    # ---------- derived helpers ----------

    @property
    def total_iterations(self) -> int:
        return sum(a.iterations for a in self.agents.values())

    @property
    def total_tool_calls(self) -> int:
        return sum(len(a.tool_calls) for a in self.agents.values())

    @property
    def providers_used(self) -> list[str]:
        seen = []
        for a in self.agents.values():
            if a.provider_used and a.model_used:
                entry = f"{a.provider_used}/{a.model_used}"
                if entry not in seen:
                    seen.append(entry)
        return seen

    def summary(self) -> str:
        lines = [
            "=" * 66,
            f"SESSION METRICS  [{self.session_id}]",
            "=" * 66,
            f"  Task:        {self.task[:80]}",
            f"  Workspace:   {self.workspace}",
            f"  Duration:    {self.duration_s:.1f}s",
            f"  Spend:       ${self.spend_usd:.4f}",
            f"  Verdict:     {self.verdict or 'none'}",
            f"  Iterations:  {self.total_iterations} total",
            f"  Tool calls:  {self.total_tool_calls} total",
            "",
        ]
        for name, am in self.agents.items():
            model_str = f"{am.provider_used}/{am.model_used}" if am.provider_used else "n/a"
            denied_str = f"  denied={am.tools_denied}" if am.tools_denied else ""
            lines.append(
                f"  [{name.upper():8s}]  status={am.status}  "
                f"iters={am.iterations}  model={model_str}"
            )
            lines.append(f"             tools={am.tool_calls}{denied_str}")
            if am.artifacts:
                lines.append(f"             artifacts={am.artifacts}")
            if am.output_preview:
                lines.append(f"             output: {am.output_preview[:120]!r}")
        if self.files_written:
            lines += ["", "  Files written:"]
            for f in self.files_written:
                lines.append(f"    {f}")
        lines.append("=" * 66)
        return "\n".join(lines)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["agents"] = {k: asdict(v) for k, v in self.agents.items()}
        return d

    def save(self, path: str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(self.to_dict()) + "\n")
        logger.info("Session metrics saved to %s", path)


class MetricsTracker:
    """
    Wrap a single execute_task_list call to collect metrics before/after.

    Usage:
        tracker = MetricsTracker()
        tracker.start(session_id, task, usage_before=fetch_credits().usage)
        results = await runner.execute_task_list(...)
        report = tracker.finish(results, usage_after=fetch_credits().usage)
    """

    def __init__(self):
        self._session_id = ""
        self._task = ""
        self._workspace = ""
        self._started_at = 0.0
        self._usage_before = 0.0

    def start(self, session_id: str, task: str, workspace: str, usage_before: float = 0.0):
        self._session_id = session_id
        self._task = task
        self._workspace = workspace
        self._started_at = time.time()
        self._usage_before = usage_before

    def finish(self, results: dict[str, Any], usage_after: float = 0.0) -> SessionReport:
        duration = time.time() - self._started_at
        spend = max(0.0, usage_after - self._usage_before)

        agents: dict[str, AgentMetrics] = {}
        verdict = None
        all_artifacts: list[str] = []

        for agent_name, result in results.items():
            tool_calls = [
                c["tool"] for c in result.get("tool_calls_log", []) if c.get("status") == "ok"
            ]
            tools_denied = [
                c["tool"] for c in result.get("tool_calls_log", []) if c.get("status") == "denied"
            ]
            artifacts = result.get("artifacts", [])
            all_artifacts.extend(artifacts)
            output = result.get("output") or ""

            if agent_name == "review":
                m = _VERDICT_RE.search(output)
                if m:
                    verdict = m.group(1).upper()

            agents[agent_name] = AgentMetrics(
                status=result.get("status", "unknown"),
                provider_used=result.get("provider_used"),
                model_used=result.get("model_used"),
                iterations=result.get("iterations", 0),
                tool_calls=tool_calls,
                tools_denied=tools_denied,
                artifacts=artifacts,
                output_preview=output[:300],
            )

        # Free-tier (:free) and local models incur zero OpenRouter credits.
        # If all models in this session are free/local, force spend to 0.0 so
        # that concurrent API usage from other processes doesn't pollute the delta.
        all_free = all(
            (am.model_used or "").endswith(":free") or (am.provider_used or "") == "local"
            for am in agents.values()
            if am.model_used
        )
        if all_free and agents:
            spend = 0.0

        return SessionReport(
            session_id=self._session_id,
            task=self._task,
            workspace=self._workspace,
            started_at=self._started_at,
            duration_s=duration,
            spend_usd=spend,
            agents=agents,
            verdict=verdict,
            files_written=all_artifacts,
        )
