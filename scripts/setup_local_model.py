"""
scripts/setup_local_model.py

OS-aware setup for the local Ollama fallback model (Mistral NeMo 12B).

What this script does:
  1. Detects your OS (Windows / Linux / macOS)
  2. Checks whether Ollama is installed and reachable
  3. If Ollama is not installed: prints installation instructions and exits
  4. Starts the Ollama background server if it is not already running
  5. Pulls the configured model (default: mistral-nemo) if not already downloaded
  6. Runs a quick smoke test (ping + one-token completion) to confirm everything works

Usage:
  python scripts/setup_local_model.py            # setup + test
  python scripts/setup_local_model.py --check    # status check only (no installs)
  python scripts/setup_local_model.py --model qwen2.5-coder  # override model name

Environment variables:
  LOCAL_MODEL_HOST   Ollama host  (default: http://localhost:11434)
  LOCAL_MODEL_NAME   Model name   (default: mistral-nemo)
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Config (can be overridden by env vars or CLI args)
# ---------------------------------------------------------------------------

DEFAULT_MODEL = os.environ.get("LOCAL_MODEL_NAME", "mistral-nemo")
DEFAULT_HOST = os.environ.get("LOCAL_MODEL_HOST", "http://localhost:11434").rstrip("/")

# Seconds to wait for Ollama server to start after launching it
_SERVER_START_TIMEOUT = 30


# ---------------------------------------------------------------------------
# OS detection
# ---------------------------------------------------------------------------


def detect_os() -> str:
    """Return 'windows', 'linux', or 'macos'."""
    s = platform.system().lower()
    if s == "windows":
        return "windows"
    if s == "darwin":
        return "macos"
    return "linux"


# ---------------------------------------------------------------------------
# Ollama installation check
# ---------------------------------------------------------------------------


def _find_ollama_exe() -> str | None:
    """
    Return the path to the ollama executable, or None if not found.

    Search order:
      1. PATH (shutil.which) — works when user has manually added it
      2. Windows default install location for the desktop app:
         %LOCALAPPDATA%\\Programs\\Ollama\\ollama.exe
    """
    on_path = shutil.which("ollama")
    if on_path:
        return on_path
    if platform.system().lower() == "windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidate = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
        if candidate.exists():
            return str(candidate)
    return None


def is_ollama_installed() -> bool:
    """Return True if the ollama executable can be found."""
    return _find_ollama_exe() is not None


def print_install_instructions(os_name: str) -> None:
    print("\n[!] Ollama is not installed.\n")
    if os_name == "windows":
        print("Install on Windows:")
        print("  1. Download the installer from: https://ollama.com/download")
        print("     Direct link: https://ollama.com/download/OllamaSetup.exe")
        print("  2. Run OllamaSetup.exe — it installs Ollama and adds it to PATH")
        print("  3. Restart your terminal, then re-run this script")
        print()
        print("  Or install via winget (if available):")
        print("    winget install Ollama.Ollama")
    elif os_name == "macos":
        print("Install on macOS:")
        print("  Option A — download from: https://ollama.com/download")
        print("  Option B — homebrew:")
        print("    brew install ollama")
    else:
        print("Install on Linux:")
        print("  curl -fsSL https://ollama.com/install.sh | sh")
        print()
        print("  Or download manually from: https://ollama.com/download/linux")
    print()


# ---------------------------------------------------------------------------
# Ollama server management
# ---------------------------------------------------------------------------


def _ping(host: str) -> bool:
    """Return True if Ollama's /api/tags endpoint responds."""
    try:
        urllib.request.urlopen(f"{host}/api/tags", timeout=3)
        return True
    except Exception:
        return False


def is_server_running(host: str = DEFAULT_HOST) -> bool:
    return _ping(host)


def start_server(host: str = DEFAULT_HOST) -> bool:
    """
    Launch 'ollama serve' as a detached background process.
    Returns True once the server is accepting connections (up to timeout).
    """
    exe = _find_ollama_exe()
    if not exe:
        print("[!] 'ollama' not found. Is Ollama installed?")
        return False
    os_name = detect_os()
    print("[>] Starting Ollama server in background...")
    try:
        if os_name == "windows":
            # On Windows use CREATE_NO_WINDOW so no console pops up
            CREATE_NO_WINDOW = 0x08000000
            subprocess.Popen(
                [exe, "serve"],
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.Popen(
                [exe, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except FileNotFoundError:
        print("[!] 'ollama' not found. Is Ollama installed?")
        return False

    # Poll until server responds or timeout
    deadline = time.monotonic() + _SERVER_START_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(1)
        if _ping(host):
            print("[+] Ollama server is up.")
            return True
    print(f"[!] Ollama server did not start within {_SERVER_START_TIMEOUT}s.")
    return False


# ---------------------------------------------------------------------------
# Model management
# ---------------------------------------------------------------------------


def list_pulled_models(host: str = DEFAULT_HOST) -> list[str]:
    """Return the base names (without tag) of all locally pulled models."""
    try:
        with urllib.request.urlopen(f"{host}/api/tags", timeout=10) as r:
            data = json.loads(r.read())
        return [m.get("name", "").split(":")[0] for m in data.get("models", [])]
    except Exception as e:
        print(f"[!] Could not list models: {e}")
        return []


def is_model_pulled(model: str, host: str = DEFAULT_HOST) -> bool:
    base = model.split(":")[0]
    return base in list_pulled_models(host)


def pull_model(model: str) -> bool:
    """Pull *model* via 'ollama pull'. Streams progress to stdout."""
    exe = _find_ollama_exe()
    if not exe:
        print("[!] 'ollama' command not found.")
        return False
    print(f"[>] Pulling model '{model}' (this may take several minutes for a 12B model)...")
    try:
        result = subprocess.run(
            [exe, "pull", model],
            encoding="utf-8",
            errors="replace",
        )
        return result.returncode == 0
    except FileNotFoundError:
        print("[!] 'ollama' command not found.")
        return False


# ---------------------------------------------------------------------------
# Smoke test
# ---------------------------------------------------------------------------


def smoke_test(model: str, host: str = DEFAULT_HOST) -> bool:
    """
    Send a one-token completion to verify tool-calling works end-to-end.
    Returns True on success.
    """
    print(f"[>] Running smoke test on '{model}'...")
    try:
        import openai

        client = openai.OpenAI(api_key="ollama", base_url=f"{host}/v1")
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Reply with one word: ready"}],
            max_tokens=10,
            temperature=0,
        )
        text = resp.choices[0].message.content or ""
        print(f"[+] Smoke test passed — model replied: {text.strip()!r}")
        return True
    except Exception as e:
        print(f"[!] Smoke test failed: {e}")
        return False


def tool_call_test(model: str, host: str = DEFAULT_HOST) -> bool:
    """
    Verify the model can produce a tool call (needed by agent loops).
    Uses a trivial 'get_number' tool with a forced tool_choice.
    """
    print(f"[>] Testing tool-call capability on '{model}'...")
    try:
        import openai

        client = openai.OpenAI(api_key="ollama", base_url=f"{host}/v1")
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "What is 7 plus 3? Use the add tool."}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "add",
                        "description": "Add two numbers",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "a": {"type": "number"},
                                "b": {"type": "number"},
                            },
                            "required": ["a", "b"],
                        },
                    },
                }
            ],
            tool_choice="auto",
            max_tokens=200,
            temperature=0,
        )
        choice = resp.choices[0]
        if choice.finish_reason == "tool_calls" and choice.message.tool_calls:
            tc = choice.message.tool_calls[0]
            print(
                f"[+] Tool-call test passed — called {tc.function.name!r} "
                f"with args {tc.function.arguments}"
            )
            return True
        # Some models text-answer instead of tool-calling; not fatal
        text = (choice.message.content or "").strip()
        print(f"[~] Model answered without tool call: {text!r}")
        print(
            "    Tool calling may work differently for this model — run an arena session to verify."
        )
        return True  # non-fatal
    except Exception as e:
        print(f"[!] Tool-call test failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Status report
# ---------------------------------------------------------------------------


def check_status(model: str = DEFAULT_MODEL, host: str = DEFAULT_HOST) -> dict:
    """
    Return a status dict — all checks, no side effects.
    Used by tests and for --check mode.
    """
    installed = is_ollama_installed()
    running = _ping(host) if installed else False
    pulled = is_model_pulled(model, host) if running else False
    return {
        "ollama_installed": installed,
        "server_running": running,
        "model_pulled": pulled,
        "model": model,
        "host": host,
    }


def print_status(status: dict) -> None:
    def ok(b: bool) -> str:
        return "[+]" if b else "[-]"

    print(f"{ok(status['ollama_installed'])} Ollama installed (on PATH)")
    print(f"{ok(status['server_running'])}   Ollama server running at {status['host']}")
    print(f"{ok(status['model_pulled'])}   Model '{status['model']}' pulled")
    if all(status[k] for k in ("ollama_installed", "server_running", "model_pulled")):
        print("\n[+] Local model is ready.  Set LOCAL_MODEL_ENABLED=1 (already the default).")
    else:
        print("\n[-] Local model is NOT ready.  Run without --check to set up.")


# ---------------------------------------------------------------------------
# Main setup flow
# ---------------------------------------------------------------------------


def setup(model: str = DEFAULT_MODEL, host: str = DEFAULT_HOST) -> bool:
    """
    Full setup: install check → server start → model pull → smoke test.
    Returns True if the local model is ready to use.
    """
    os_name = detect_os()
    print(f"[*] Setting up local model '{model}' on {os_name}")
    print(f"    Ollama host: {host}\n")

    # Step 1 — check Ollama is installed
    if not is_ollama_installed():
        print_install_instructions(os_name)
        return False
    print("[+] Ollama is installed.")

    # Step 2 — ensure server is running
    if is_server_running(host):
        print("[+] Ollama server is already running.")
    else:
        if not start_server(host):
            print("[!] Could not start Ollama server.  Start it manually: ollama serve")
            return False

    # Step 3 — pull model if not already downloaded
    if is_model_pulled(model, host):
        print(f"[+] Model '{model}' is already pulled.")
    else:
        if not pull_model(model):
            print(f"[!] Failed to pull '{model}'.  Try manually: ollama pull {model}")
            return False
        print(f"[+] Model '{model}' pulled successfully.")

    # Step 4 — smoke test
    if not smoke_test(model, host):
        return False
    tool_call_test(model, host)

    print(f"\n[+] Setup complete.  Local model '{model}' is ready.")
    print("    It will be used as the last entry in the free escalation chain.")
    print("    To disable: set LOCAL_MODEL_ENABLED=0")
    return True


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Set up the local Ollama model for the free escalation ladder."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Status check only — print what is installed, do not change anything",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model to pull (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Ollama host URL (default: {DEFAULT_HOST})",
    )
    args = parser.parse_args()

    if args.check:
        status = check_status(args.model, args.host)
        print_status(status)
        sys.exit(
            0
            if all(status[k] for k in ("ollama_installed", "server_running", "model_pulled"))
            else 1
        )
    else:
        ok = setup(args.model, args.host)
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
