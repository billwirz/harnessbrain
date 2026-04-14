"""
tools/__init__.py

Central registry mapping tool names to async callables and their
JSON schemas (Anthropic tool_use format — converted per-provider in providers/).
"""

from tools.aws_tools import aws_deploy
from tools.file_tools import delete_file, list_files, read_file, search_files, write_file
from tools.git_tools import git_commit, git_diff, git_push, git_status
from tools.screenshot_tools import take_screenshot
from tools.shell_tools import run_shell

TOOL_REGISTRY = {
    "read_file": read_file,
    "write_file": write_file,
    "search_files": search_files,
    "list_files": list_files,
    "delete_file": delete_file,
    "run_shell": run_shell,
    "take_screenshot": take_screenshot,
    "git_status": git_status,
    "git_diff": git_diff,
    "git_commit": git_commit,
    "git_push": git_push,
    "aws_deploy": aws_deploy,
}

TOOL_SCHEMAS = {
    "read_file": {
        "name": "read_file",
        "description": "Read the contents of a file at the given path.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or repo-relative file path"},
            },
            "required": ["path"],
        },
    },
    "write_file": {
        "name": "write_file",
        "description": "Write content to a file. Requires human approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    "search_files": {
        "name": "search_files",
        "description": "Search for a pattern across files in the repo.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regex or literal string to search for",
                },
                "path": {
                    "type": "string",
                    "description": "Directory to search in (default: project root)",
                },
            },
            "required": ["pattern"],
        },
    },
    "list_files": {
        "name": "list_files",
        "description": (
            "List all files under a directory (relative to workspace root). "
            "Useful for orienting in an unfamiliar or sparse repo. "
            "Returns relative paths, skips .git."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Directory to list (default: workspace root '.')",
                },
            },
            "required": [],
        },
    },
    "delete_file": {
        "name": "delete_file",
        "description": "Delete a file. Requires human approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
            },
            "required": ["path"],
        },
    },
    "run_shell": {
        "name": "run_shell",
        "description": (
            "Run a shell command. Read-only commands only in Phase 1. "
            "On Windows, common Unix commands (ls, find, cat, grep, head, tail) are "
            "automatically translated to CMD/PowerShell equivalents. "
            "Prefer read_file and search_files for file access — they are cross-platform "
            "and always available."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default: 30)"},
            },
            "required": ["command"],
        },
    },
    "take_screenshot": {
        "name": "take_screenshot",
        "description": "Take a full-page screenshot of a URL using Playwright.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "output_path": {"type": "string", "description": "Optional path to save the PNG"},
            },
            "required": ["url"],
        },
    },
    "git_status": {
        "name": "git_status",
        "description": "Show the working tree status.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    "git_diff": {
        "name": "git_diff",
        "description": "Show diff of staged or unstaged changes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "Branch or commit ref (optional)"},
            },
            "required": [],
        },
    },
    "git_commit": {
        "name": "git_commit",
        "description": "Stage all changes and create a commit. Requires human approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
            },
            "required": ["message"],
        },
    },
    "git_push": {
        "name": "git_push",
        "description": "Push the current branch to origin. Requires human approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "branch": {"type": "string"},
            },
            "required": ["branch"],
        },
    },
    "aws_deploy": {
        "name": "aws_deploy",
        "description": "Run CDK deploy for a stack and environment. Phase 2+, requires approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "stack": {"type": "string"},
                "env": {"type": "string", "enum": ["staging", "production"]},
                "dry_run": {"type": "boolean"},
            },
            "required": ["stack", "env"],
        },
    },
}
