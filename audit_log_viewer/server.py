"""
audit_log_viewer/server.py

Lightweight HTTP server that serves the audit-log viewer UI and exposes
a small JSON API for reading runtime files.

Usage:
    python audit_log_viewer/server.py [--port 7474] [--host 127.0.0.1]

Endpoints:
    GET  /                         → serves index.html
    GET  /api/audit                → parsed JSONL audit log entries
    GET  /api/state                → raw parsed agent_state.json
    GET  /api/logs                 → serve.log lines (plain text, split)
    GET  /api/files                → list of all files in runtime/
    GET  /api/file?path=<relpath>  → raw content of a single runtime file
    GET  /api/stats                → summary statistics over audit log

Security:
    File-content API is sandboxed: only files inside runtime/ are readable.
    Path traversal attempts return 403.
"""

import argparse
import json
import logging
import mimetypes
import os
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Reconfigure stdout/stderr before any output (CLAUDE.md ENTRYPOINT_STDOUT rule).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
logger = logging.getLogger(__name__)

_HERE = Path(__file__).parent
_REPO_ROOT = _HERE.parent
_RUNTIME_DIR = Path(os.environ.get("RUNTIME_DIR", str(_REPO_ROOT / "runtime")))
_AUDIT_LOG = Path(os.environ.get("AUDIT_LOG", str(_RUNTIME_DIR / "agent_audit.jsonl")))
_STATE_FILE = Path(os.environ.get("STATE_FILE", str(_RUNTIME_DIR / "agent_state.json")))
_SERVE_LOG = _RUNTIME_DIR / "serve.log"
_STATIC_DIR = _HERE / "static"


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------


def _safe_runtime_path(rel: str) -> Path | None:
    """Return absolute Path only if it stays inside _RUNTIME_DIR, else None."""
    try:
        candidate = (_RUNTIME_DIR / rel).resolve()
        if str(candidate).startswith(str(_RUNTIME_DIR.resolve())):
            return candidate
    except Exception:
        pass
    return None


def _read_audit_log() -> list[dict]:
    """Parse agent_audit.jsonl → list of dicts, newest-first."""
    entries: list[dict] = []
    if not _AUDIT_LOG.exists():
        return entries
    try:
        raw = _AUDIT_LOG.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(raw.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                record.setdefault("_line", i + 1)
                entries.append(record)
            except json.JSONDecodeError:
                entries.append({"_line": i + 1, "_raw": line, "_parse_error": True})
    except OSError as exc:
        logger.error("Could not read audit log: %s", exc)
    # Return newest-first so the table shows recent activity at the top.
    entries.reverse()
    return entries


def _read_state() -> dict:
    """Parse agent_state.json → dict."""
    if not _STATE_FILE.exists():
        return {}
    try:
        return json.loads(_STATE_FILE.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Could not read state file: %s", exc)
        return {"_error": str(exc)}


def _read_serve_log(max_lines: int = 500) -> list[str]:
    """Return the last *max_lines* lines of serve.log."""
    if not _SERVE_LOG.exists():
        return []
    try:
        lines = _SERVE_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max_lines:]
    except OSError as exc:
        logger.error("Could not read serve log: %s", exc)
        return []


def _list_runtime_files() -> list[dict]:
    """Walk runtime/ and return metadata for each file."""
    files: list[dict] = []
    if not _RUNTIME_DIR.exists():
        return files
    for p in sorted(_RUNTIME_DIR.rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(_RUNTIME_DIR))
        try:
            stat = p.stat()
            files.append(
                {
                    "name": p.name,
                    "path": rel,
                    "size_bytes": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                    "extension": p.suffix.lstrip(".") or "txt",
                }
            )
        except OSError:
            continue
    return files


def _compute_stats(entries: list[dict]) -> dict:
    """Derive summary stats from audit log entries."""
    total = len(entries)
    by_event: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    durations_ms: list[float] = []

    # Build a lookup of pre_tool entries indexed by (tool, approx_ts) to
    # compute call durations where pre→post pairs exist.
    pre_map: dict[str, str] = {}  # tool → last pre_ts (ISO string)

    # entries are newest-first; iterate oldest-first for duration pairing.
    for entry in reversed(entries):
        if "_parse_error" in entry:
            by_event["_parse_error"] = by_event.get("_parse_error", 0) + 1
            continue
        ev = entry.get("event", "unknown")
        by_event[ev] = by_event.get(ev, 0) + 1

        tool = entry.get("tool", "")
        if tool:
            by_tool[tool] = by_tool.get(tool, 0) + 1

        ts_str = entry.get("ts", "")
        if ev == "pre_tool" and tool and ts_str:
            pre_map[tool] = ts_str
        elif ev == "post_tool" and tool and ts_str and tool in pre_map:
            try:
                pre_dt = datetime.fromisoformat(pre_map[tool])
                post_dt = datetime.fromisoformat(ts_str)
                dur = (post_dt - pre_dt).total_seconds() * 1000
                if 0 <= dur < 300_000:  # sanity: < 5 min
                    durations_ms.append(dur)
            except ValueError:
                pass
            del pre_map[tool]

    avg_dur = sum(durations_ms) / len(durations_ms) if durations_ms else 0

    return {
        "total_entries": total,
        "by_event": by_event,
        "by_tool": by_tool,
        "tool_call_count": sum(1 for e in entries if e.get("event") == "pre_tool"),
        "avg_tool_duration_ms": round(avg_dur, 1),
        "min_tool_duration_ms": round(min(durations_ms), 1) if durations_ms else 0,
        "max_tool_duration_ms": round(max(durations_ms), 1) if durations_ms else 0,
    }


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # suppress default per-request noise
        logger.debug("HTTP %s", fmt % args)

    def _send_json(self, data, status: int = 200):
        body = json.dumps(data, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, path: Path):
        if not path.exists() or not path.is_file():
            self.send_error(404, "File not found")
            return
        mime, _ = mimetypes.guess_type(str(path))
        mime = mime or "application/octet-stream"
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        # --- Static files ---
        if route == "/" or route == "/index.html":
            self._send_static(_STATIC_DIR / "index.html")
            return

        if not route.startswith("/api"):
            # Serve other static assets (css, js, icons…)
            rel = route.lstrip("/")
            self._send_static(_STATIC_DIR / rel)
            return

        # --- API routes ---
        if route == "/api/audit":
            entries = _read_audit_log()
            self._send_json({"entries": entries, "count": len(entries)})

        elif route == "/api/state":
            self._send_json(_read_state())

        elif route == "/api/logs":
            lines = _read_serve_log()
            self._send_json({"lines": lines, "count": len(lines)})

        elif route == "/api/files":
            self._send_json({"files": _list_runtime_files()})

        elif route == "/api/file":
            rel = qs.get("path", [""])[0]
            if not rel:
                self._send_json({"error": "?path= is required"}, status=400)
                return
            safe = _safe_runtime_path(rel)
            if safe is None:
                self._send_json({"error": "Path not allowed"}, status=403)
                return
            if not safe.exists():
                self._send_json({"error": "File not found"}, status=404)
                return
            try:
                content = safe.read_text(encoding="utf-8", errors="replace")
                self._send_json(
                    {
                        "path": rel,
                        "content": content,
                        "size_bytes": safe.stat().st_size,
                    }
                )
            except OSError as exc:
                self._send_json({"error": str(exc)}, status=500)

        elif route == "/api/stats":
            entries = _read_audit_log()
            self._send_json(_compute_stats(entries))

        else:
            self._send_json({"error": "Unknown route"}, status=404)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser(description="Audit Log Viewer — local dev server")
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=7474, help="Port (default: 7474)")
    args = ap.parse_args()

    server = HTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    logger.info("Audit Log Viewer running → %s  (Ctrl+C to stop)", url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Server stopped.")


if __name__ == "__main__":
    main()
