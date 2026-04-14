"""
orchestrator/audit_hook.py

Called by .claude/settings.json hooks before and after every tool call.
Logs all tool invocations to an append-only audit log file.

Usage (from settings.json):
  "PreToolCall":  python3 orchestrator/audit_hook.py pre_tool  "$TOOL_NAME" "$TOOL_INPUT"
  "PostToolCall": python3 orchestrator/audit_hook.py post_tool "$TOOL_NAME" "$TOOL_OUTPUT"
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# Reconfigure stdout/stderr before any output (CLAUDE.md ENTRYPOINT_STDOUT rule).
# audit_hook.py is exec'd by Claude Code hooks — output may contain arbitrary Unicode.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_REPO_ROOT = Path(__file__).parent.parent
AUDIT_LOG = Path(os.environ.get("AUDIT_LOG", str(_REPO_ROOT / "runtime" / "agent_audit.jsonl")))
logger = logging.getLogger(__name__)


def _append(record: dict):
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as e:
        logger.error("Audit log write failed: %s", e)


def main():
    if len(sys.argv) < 2:
        return

    event = sys.argv[1]
    now = datetime.now(timezone.utc).isoformat()

    if event == "pre_tool" and len(sys.argv) >= 4:
        _append({"ts": now, "event": "pre_tool", "tool": sys.argv[2], "input": sys.argv[3][:500]})

    elif event == "post_tool" and len(sys.argv) >= 4:
        _append({"ts": now, "event": "post_tool", "tool": sys.argv[2], "output": sys.argv[3][:500]})

    elif event == "agent_start":
        _append({"ts": now, "event": "agent_start"})

    elif event == "session_end":
        _append({"ts": now, "event": "session_end"})


if __name__ == "__main__":
    main()
