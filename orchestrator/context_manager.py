"""
orchestrator/context_manager.py

Maintains isolated message histories per (session_id, agent_name) pair.
Prevents cross-contamination between agents and sessions.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime


@dataclass
class AgentContext:
    session_id: str
    agent_name: str
    messages: list = field(default_factory=list)
    artifacts: list = field(default_factory=list)  # screenshot paths, file paths, etc.

    def add_user_message(self, content):
        self.messages.append({"role": "user", "content": content})

    def add_assistant_response(self, response_text: str, tool_calls: list):
        """
        Store the assistant turn. We keep a provider-agnostic format here:
        text content + tool_use blocks stored as dicts.
        """
        content = []
        if response_text:
            content.append({"type": "text", "text": response_text})
        content.extend(
            {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
            for tc in tool_calls
        )
        self.messages.append({"role": "assistant", "content": content})

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "agent_name": self.agent_name,
            "messages": self.messages,
            "artifacts": self.artifacts,
            "checkpointed_at": datetime.now(UTC).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AgentContext":
        obj = cls(session_id=data["session_id"], agent_name=data["agent_name"])
        obj.messages = data.get("messages", [])
        obj.artifacts = data.get("artifacts", [])
        return obj

    def add_tool_results(self, results: list[dict]):
        """
        results is a list of {"tool_use_id": ..., "content": ...}
        Stored as a user message (Anthropic convention; converted per-provider in agent_runner).
        """
        self.messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", **r} for r in results],
            }
        )


class ContextManager:
    def __init__(self):
        self._contexts: dict[str, AgentContext] = {}

    def get_or_create(self, session_id: str, agent_name: str) -> AgentContext:
        key = f"{session_id}:{agent_name}"
        if key not in self._contexts:
            self._contexts[key] = AgentContext(session_id=session_id, agent_name=agent_name)
        return self._contexts[key]

    def clear_session(self, session_id: str):
        keys = [k for k in self._contexts if k.startswith(f"{session_id}:")]
        for k in keys:
            del self._contexts[k]
