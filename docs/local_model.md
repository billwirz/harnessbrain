# Local Model Fallback (Ollama + Mistral NeMo 12B)

The free escalation chain ends with a locally-running model so that work never
stops due to OpenRouter rate limits or a lost internet connection.

```
deepseek-chat-v3 → llama-4-maverick → qwen3-235b → llama-4-scout → qwen3-30b → gemma-3-27b → [local/mistral-nemo]
```

When all OpenRouter models are exhausted or unreachable, the chain falls through
to `local/mistral-nemo` — an Ollama instance running on your machine.

---

## Quick start

```bash
python scripts/setup_local_model.py
```

That's it.  The script is OS-aware: it checks whether Ollama is installed,
starts the server if it is not running, pulls the model, and runs a smoke test.

---

## Manual setup

### Step 1 — Install Ollama

**Windows**
```
# Option A — download installer:
https://ollama.com/download/OllamaSetup.exe

# Option B — winget:
winget install Ollama.Ollama
```

**macOS**
```bash
# Option A — download from https://ollama.com/download
# Option B — homebrew:
brew install ollama
```

**Linux**
```bash
curl -fsSL https://ollama.com/install.sh | sh
```

### Step 2 — Start the server

Ollama starts automatically after installation on Windows and macOS.
On Linux, start it manually:
```bash
ollama serve &
```

The server listens on `http://localhost:11434` by default.

### Step 3 — Pull the model

```bash
ollama pull mistral-nemo
```

Mistral NeMo 12B is ~7 GB.  The download is a one-time operation.

### Step 4 — Verify

```bash
python scripts/setup_local_model.py --check
```

Expected output:
```
[+] Ollama installed (on PATH)
[+]   Ollama server running at http://localhost:11434
[+]   Model 'mistral-nemo' pulled

[+] Local model is ready.  Set LOCAL_MODEL_ENABLED=1 (already the default).
```

---

## Configuration

| Environment variable   | Default                      | Purpose |
|------------------------|------------------------------|---------|
| `LOCAL_MODEL_ENABLED`  | `1`                          | Set to `0` to remove local model from chain |
| `LOCAL_MODEL_HOST`     | `http://localhost:11434`     | Ollama server URL (change for remote Ollama) |
| `LOCAL_MODEL_NAME`     | `mistral-nemo`               | Model name used in setup script |

The model name in the chain is set in `config/models.yaml` under
`profiles.free.capability_ladder` (last entry: `local/mistral-nemo`).
To swap the model, update both the YAML and pull the new model with `ollama pull <name>`.

---

## Why Mistral NeMo 12B?

| Property | Value |
|----------|-------|
| Parameters | 12.2 B |
| Context window | 128 K tokens |
| Tool / function calling | Yes (native Mistral format) |
| Quantisation | Q4_K_M (~7 GB) |
| Licence | Apache 2.0 |
| Strong at | Instruction following, code, structured JSON, tool calls |

It fits comfortably in 8–12 GB VRAM (or CPU-only at reduced speed).
It natively supports OpenAI-compatible tool calling, which is required by
the `feature`, `test`, and `review` agents.

### Alternative models

To use a different model, update `config/models.yaml`:
```yaml
- local/qwen2.5-coder:7b    # smaller, faster; good for code
- local/deepseek-coder-v2   # 16B coding specialist
- local/llama3.2:3b         # tiny, ultra-fast, weaker reasoning
```

Then pull it:
```bash
ollama pull qwen2.5-coder:7b
```

---

## How it works in the chain

`providers/ollama_provider.py` (`OllamaProvider`, provider name `"local"`) connects
to Ollama's OpenAI-compatible endpoint at `{LOCAL_MODEL_HOST}/v1`.
It reuses the same message-format converters as `OpenRouterProvider` so the
agent loop sees identical request/response shapes.

Error handling:
- Ollama not running → `ProviderCapabilityError` → chain falls through (no crash)
- Model not pulled  → `ProviderCapabilityError` → chain falls through
- Connection refused → same

The local provider never raises `ProviderRateLimitError` — it has no quota.

---

## Keeping Ollama running as a service

### Windows (background service via Task Scheduler)

Ollama installs as a system tray app on Windows and auto-starts with login.
If you disabled it, re-enable from the system tray or run:
```
ollama serve
```

### Linux (systemd)

```bash
# Ollama's install script sets this up automatically.
# To check:
systemctl status ollama

# To enable on boot:
sudo systemctl enable --now ollama
```

### macOS

Ollama registers as a login item.  To start manually:
```bash
ollama serve
```

---

## CI / environments without Ollama

Set `LOCAL_MODEL_ENABLED=0` to exclude the local model from the chain.
No Ollama dependency is imported at load time — the provider is only
instantiated when the chain reaches the `local/` entry.

```bash
LOCAL_MODEL_ENABLED=0 python -m pytest tests/
```
