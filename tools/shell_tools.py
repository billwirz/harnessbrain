"""
tools/shell_tools.py

Safe subprocess wrapper with a read-only allowlist for Phase 1.
Write/mutating commands require Phase 2+ or explicit approval.

Windows note: Unix shell commands (ls, find, cat) are automatically translated
to their CMD equivalents. Use read_file/search_files for file access instead
when possible — they are cross-platform and work in all phases.
"""

import logging
import os
import re
import shlex
import subprocess
import sys

from tools.context import WORKSPACE_ROOT

logger = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

# Commands that are always allowed regardless of phase
READ_ONLY_PREFIXES = (
    "git status",
    "git diff",
    "git log",
    "git show",
    "git branch",
    "pytest",
    "python3 -m pytest",
    "python -m pytest",
    "ls",
    "cat",
    "head",
    "tail",
    "grep",
    "find",
    "pip list",
    "pip show",
    "echo",
    # Windows equivalents
    "dir",
    "type",
    "where",
    "findstr",
)

_FIND_NAME_RE = re.compile(r"-name\s+[\"']?([^\s\"']+)[\"']?")


def _is_read_only(command: str) -> bool:
    stripped = command.strip()
    return any(stripped.startswith(prefix) for prefix in READ_ONLY_PREFIXES)


def _translate_for_windows(command: str) -> str:
    """
    Translate the most common Unix commands to Windows CMD equivalents so
    that agents running on Windows don't loop on FileNotFoundError.
    """
    cmd = command.strip()

    # ls → dir
    if cmd in ("ls", "ls -la", "ls -l", "ls -a", "ls -al"):
        return "dir"
    if cmd.startswith("ls "):
        return "dir " + cmd[3:]

    # cat → type
    if cmd.startswith("cat "):
        return "type " + cmd[4:]

    # find . -type f -name "*.py" | head -N  → dir /s /b *.py (excluding .git)
    if cmd.startswith("find "):
        m = _FIND_NAME_RE.search(cmd)
        if m:
            pattern = m.group(1)
            return f'dir /s /b {pattern} | findstr /v "\\.git\\"'
        # find without -name — list everything except .git
        return 'dir /s /b | findstr /v "\\.git\\"'

    # head / tail — no direct equivalent; approximate with PowerShell
    if cmd.startswith(("head ", "tail ")):
        parts = cmd.split()
        # head -N file or tail -N file
        if len(parts) == 3 and parts[1].lstrip("-").isdigit():
            n, path = parts[1].lstrip("-"), parts[2]
            if parts[0] == "head":
                return f"powershell -Command \"Get-Content '{path}' | Select-Object -First {n}\""
            return f"powershell -Command \"Get-Content '{path}' | Select-Object -Last {n}\""
        if len(parts) == 2:
            path = parts[1]
            n = "10"
            if parts[0] == "head":
                return f"powershell -Command \"Get-Content '{path}' | Select-Object -First {n}\""
            return f"powershell -Command \"Get-Content '{path}' | Select-Object -Last {n}\""

    # grep → findstr
    if cmd.startswith("grep "):
        return "findstr " + cmd[5:]

    # sleep N → ping loopback N+1 times (1s interval = N seconds delay).
    # Avoids spawning a child process (PowerShell), which would hang the
    # subprocess timeout on Windows because cmd.exe exits but the child
    # keeps holding the stdout/stderr handles.
    if cmd.startswith("sleep "):
        try:
            seconds = int(cmd.split()[1])
        except (IndexError, ValueError):
            seconds = 1
        return f"ping -n {seconds + 1} 127.0.0.1"

    return command


async def run_shell(command: str, timeout: int = 30) -> dict:
    phase = int(os.environ.get("PHASE", "1"))
    if phase < 2 and not _is_read_only(command):
        return {"error": f"Command not permitted in Phase {phase}: {command!r}"}

    actual_command = _translate_for_windows(command) if IS_WINDOWS else command
    if IS_WINDOWS and actual_command != command:
        logger.info("SHELL (translated for Windows): %r -> %r", command, actual_command)
    else:
        logger.info("SHELL: %s", actual_command)

    workspace = str(WORKSPACE_ROOT.get())
    try:
        if IS_WINDOWS:
            # Use Popen so we can kill the entire process tree on timeout.
            # subprocess.run with shell=True only kills cmd.exe, leaving child
            # processes holding the stdout pipe open — communicate() then blocks.
            proc = subprocess.Popen(
                actual_command,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=workspace,
            )
            try:
                stdout_data, stderr_data = proc.communicate(timeout=timeout)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                )
                proc.communicate()  # drain pipes after kill
                return {"error": f"Command timed out after {timeout}s: {command!r}"}
        else:
            result = subprocess.run(
                shlex.split(actual_command),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=workspace,
            )
            stdout_data, stderr_data, returncode = result.stdout, result.stderr, result.returncode

        stdout = stdout_data
        if IS_WINDOWS and actual_command != command:
            stdout = (
                f"[Note: '{command}' was translated to '{actual_command}' for Windows. "
                f"Output is in Windows CMD format, not Unix format.]\n{stdout}"
            )
        return {
            "stdout": stdout[:10000],
            "stderr": stderr_data[:2000],
            "returncode": returncode,
        }
    except subprocess.TimeoutExpired:
        return {"error": f"Command timed out after {timeout}s: {command!r}"}
    except FileNotFoundError as e:
        if IS_WINDOWS:
            return {
                "error": (
                    f"Command not found on Windows: {e}. "
                    "Use read_file to read files, search_files to find files by pattern, "
                    "or prefix with 'powershell -Command' for PowerShell syntax."
                )
            }
        return {"error": str(e)}
    except ValueError as e:
        return {"error": str(e)}
