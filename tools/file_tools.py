"""
tools/file_tools.py

File read/write/search/delete with path sandboxing.
All paths are constrained to the active WORKSPACE_ROOT to prevent directory
traversal. WORKSPACE_ROOT defaults to PROJECT_ROOT (the harness directory)
but is overridden per-session when agents target an external repository.
"""

import re
from pathlib import Path

from tools.context import WORKSPACE_ROOT


def _safe_path(path: str) -> Path:
    root = WORKSPACE_ROOT.get()
    resolved = (root / path).resolve()
    root_resolved = root.resolve()
    # Use is_relative_to for correct Windows case-insensitive containment check
    # and to avoid the str.startswith prefix-collision bug (arena-1 vs arena-10).
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path {path!r} escapes workspace root ({root})")
    return resolved


async def read_file(path: str) -> dict:
    try:
        p = _safe_path(path)
        return {"content": p.read_text(encoding="utf-8", errors="replace"), "path": str(p)}
    except (ValueError, OSError) as e:
        return {"error": str(e)}


async def write_file(path: str, content: str) -> dict:
    try:
        p = _safe_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return {"status": "written", "path": str(p)}
    except (ValueError, OSError) as e:
        return {"error": str(e)}


async def search_files(pattern: str, path: str = ".") -> dict:
    _EXTENSIONS = {".py", ".md", ".yaml", ".yml", ".json", ".txt"}
    try:
        search_root = _safe_path(path)
        rx = re.compile(pattern)
        lines = []
        for file in search_root.rglob("*"):
            if file.suffix not in _EXTENSIONS or not file.is_file():
                continue
            try:
                for lineno, line in enumerate(file.read_text(errors="replace").splitlines(), 1):
                    if rx.search(line):
                        rel = file.relative_to(WORKSPACE_ROOT.get())
                        lines.append(f"{rel}:{lineno}:{line}")
                        if len(lines) >= 200:
                            break
            except OSError:
                continue
            if len(lines) >= 200:
                break
        return {"matches": "\n".join(lines)[:5000], "pattern": pattern}
    except (ValueError, re.error) as e:
        return {"error": str(e)}


async def list_files(path: str = ".") -> dict:
    """
    List all files under *path* relative to the workspace root.
    Skips .git directories. Returns paths relative to the workspace root.
    """
    try:
        search_root = _safe_path(path)
        ws_root = WORKSPACE_ROOT.get()
        files = []
        for entry in sorted(search_root.rglob("*")):
            if entry.is_file() and ".git" not in entry.parts:
                try:
                    rel = entry.relative_to(ws_root)
                    files.append(str(rel))
                except ValueError:
                    files.append(str(entry))
            if len(files) >= 300:
                files.append("...(truncated)")
                break
        return {
            "files": "\n".join(files) if files else "(empty directory)",
            "path": str(search_root),
        }
    except (ValueError, OSError) as e:
        return {"error": str(e)}


async def delete_file(path: str) -> dict:
    try:
        p = _safe_path(path)
        if not p.exists():
            return {"error": f"File not found: {path}"}
        p.unlink()
        return {"status": "deleted", "path": str(p)}
    except (ValueError, OSError) as e:
        return {"error": str(e)}
