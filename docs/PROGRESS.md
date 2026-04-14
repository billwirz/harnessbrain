# Harness Optimisation Progress

> **Purpose:** External working memory for the Claude Code optimisation process.
> Each session appends to this file. This is how we stop, commit, and resume without
> losing context about what was tried, what worked, and what's next.
>
> **Audience:** Both humans and agents. If you are an agent reading this: treat it as
> authoritative context about the current state of the harness.

---

## Session log

### 2026-04-11 — Session 1: Foundation fixes

**Goal:** Address the four hardest user pain points before adding new capability.

**What was broken (diagnosis):**

1. **CCL workspace hang** — When `repo: ~/missing/path  task` failed workspace setup,
   the router sent an error and stopped. When the user said "I've created the folder",
   the CCL received it as a fresh conversational message. The LLM-based intent parser
   (free models → unreliable JSON) returned `direct_reply` or garbage, so nothing happened.
   The session just hung waiting for user input that would never be interpreted correctly.

2. **CCL LLM fragility** — The CCL called a free LLM (minimax-m2.5, gemma) to parse
   EVERY inbound message, including structured ones like `C:\Users\billa\Code\arena - add tests`.
   Free models frequently returned invalid JSON, malformed structures, or empty responses.
   The fallback was "pass through unchanged", which meant workspace prefixes weren't injected
   and agents ran in PROJECT_ROOT instead of the user's project.

3. **Free model chain stale** — The chain included `openai/gpt-oss-120b:free` which is
   almost certainly not a valid OpenRouter model ID. Also `nvidia/nemotron-3-super-120b-a12b:free`
   may not support tool calling. The chain was never empirically validated.

4. **No session memory** — Each arena run started cold with no context about what had
   worked or failed before. The harness couldn't learn from its own history.

**What was changed:**

| File | Change |
|------|--------|
| `bridge/conversational_layer.py` | Major refactor: deterministic fast-path for path messages; `pending_workspace_retry` state; pre-validation of workspace paths before routing; LLM only called for genuinely ambiguous conversational messages |
| `orchestrator/memory.py` | NEW: lightweight JSONL session memory; `record_session()`, `load_recent_sessions()`, `format_context_for_agent()` |
| `scripts/arena_drive.py` | Records session outcome to memory after each run; displays recent session context + pass rate at start |
| `config/models.yaml` | Updated free chain: llama-4-maverick → llama-4-scout → qwen3-235b → qwen3-30b → gemma-3-27b; CCL/task_planner use smaller qwen3-30b (faster, good JSON) |
| `docs/PROGRESS.md` | This file (NEW) |

**Key architectural decision: CCL fast-path**

The root insight: most real user messages are NOT ambiguous. They're one of:
- A structured `repo: path  task` message → parse with regex, no LLM needed
- A bare Windows path like `C:\...\arena - task` → same
- A mode switch ("structured mode") → regex
- A protocol message (APPROVE/DENY) → pass through

LLM should only be called for genuinely conversational messages ("fix the login bug in my arena project") where the user is relying on the default workspace being remembered. This is maybe 20% of messages in practice.

**Workspace retry flow (new):**

```
User: "repo: ~/missing/path  add tests"
CCL:  [path detected by regex, not LLM]
CCL:  [_validate_workspace fails — ~/missing/path doesn't exist]
CCL:  "I can't find that folder: /home/user/missing/path
       Create it and say 'done' — I'll remember the task."
      → prefs: pending_workspace_retry = {workspace: "~/missing/path", task: "add tests"}

User: "done"  (or "created" or "ready" or just the corrected path)
CCL:  [_RETRY_RE matches]
CCL:  [_try_workspace_retry called]
CCL:  [_validate_workspace — now it exists]
CCL:  "Found it — setting up workspace at ~/missing/path..."
      → routes "repo: ~/missing/path  add tests" to Router
```

**What still needs validation:**

- [ ] New free model chain (llama-4-maverick etc) — needs a real arena run to confirm tool calling works
- [ ] CCL retry flow — needs an e2e test (currently no CCL unit tests exist)
- [ ] Memory module integration — needs first few arena runs to verify JSONL recording
- [ ] Check if llama-4-maverick:free actually supports OpenRouter tool-use format

---

## Session log (continued)

### 2026-04-11 — Session 2: 404 and 429 fixes

**Goal:** Fix two production failure modes reported by user: model-not-found 404s, and
rate-limit 429s that thrash instead of backing off properly.

**Root causes diagnosed:**

1. **404 crashes** — `openai.NotFoundError` was not caught in `OpenRouterProvider.complete()`.
   It propagated as an unhandled exception and crashed the run (no fallback to next model).

2. **429 thrashing** — `RATE_LIMIT_RETRIES = 3` with `[2, 4, 8]s` backoff is useless for
   OpenRouter free-tier rate limits, which have a 60-second window (typically 20 RPM / 200 RPD).
   Retrying the same model after 2–8 seconds just hits the same 429 again.
   The right approach: skip the failed model immediately, move to the next in chain, and only
   come back after a 65s cooldown (per-model, tracked in provider class).

3. **502/503/504 upstream errors** — Also uncaught. OpenRouter occasionally proxies errors from
   upstream providers as 502–504. Should fall through to next model, not crash.

4. **Model list stale** — Primary model was still llama-4-maverick despite DeepSeek V3 0324
   being the strongest free coding model on OpenRouter.

**What was changed:**

| File | Change |
|------|--------|
| `providers/openrouter_provider.py` | Added per-model cooldown: `_model_ready_after` dict + `get_model_wait()` + `_record_rate_limit()`. Catches `NotFoundError` → `ProviderCapabilityError`, `APIStatusError` 502-504 → `ProviderCapabilityError`. `RateLimitError` now calls `_record_rate_limit()` before raising. |
| `orchestrator/agent_runner.py` | `RATE_LIMIT_RETRIES = 0` (no retry on same model). `_complete_with_retry` checks `get_model_wait()` and sleeps asynchronously before each request. Chain loop now has 2 passes: pass 1 = normal; pass 2 = retry after rate limits (cooldowns gate each request via `get_model_wait`). Rate limit and token limit handlers split (token limit doesn't trigger chain retry). |
| `config/models.yaml` | Added `deepseek/deepseek-chat-v3-0324:free` as primary (best free coding model). Chain is now 6 entries: deepseek → llama-4-maverick → qwen3-235b → llama-4-scout → qwen3-30b → gemma-3-27b. |
| `CLAUDE.md` | Updated free profile table to match new model chain. |

**Test result: 248 passed.**

**Rate limit algorithm (new):**

```
On 429:
  1. provider._record_rate_limit(model) — sets model cooldown for 65s
  2. Raise ProviderRateLimitError
  3. run_agent catches it, sets had_rate_limit=True, moves to next model in chain
  4. If all models exhausted and had_rate_limit: retry chain from top
  5. _complete_with_retry checks get_model_wait() before each request — sleeps if needed
  6. Net effect: chain retries after cooldowns expire, no busy-wait, no wasted calls
```

---

---

### 2026-04-11 — Session 3: Local model fallback (Ollama)

**Goal:** Eliminate "hard stop" at OpenRouter rate limits by adding a local model
as the ultimate chain fallback — no rate limits, works offline.

**Design decisions:**

| Decision | Rationale |
|----------|-----------|
| Ollama for local serving | OpenAI-compatible API → reuse existing message converters; best cross-platform support |
| Mistral NeMo 12B | 128K context, native tool calling, 7 GB Q4_K_M, Apache 2 licence |
| Provider name `local` | Communicates intent; distinct from all remote providers |
| Default `LOCAL_MODEL_ENABLED=1` | "By default, use this" — failure is graceful (ProviderCapabilityError if Ollama not running) |
| Position: last in chain | Only reached when all OpenRouter models exhausted; OpenRouter is faster for most tasks |

**What was changed:**

| File | Change |
|------|--------|
| `providers/ollama_provider.py` | NEW: `OllamaProvider` — OpenAI SDK → localhost:11434/v1; handles connection/not-found errors as ProviderCapabilityError |
| `providers/__init__.py` | Registered `"local"` → `OllamaProvider` |
| `config/models.yaml` | Added `local/mistral-nemo` at end of free ladder and all free overrides |
| `config/models_loader.py` | Filters `local/` entries when `LOCAL_MODEL_ENABLED != "1"` |
| `scripts/setup_local_model.py` | NEW: OS-aware setup (Windows/Linux/macOS) — install check, server start, model pull, smoke test, tool-call test |
| `docs/local_model.md` | NEW: full setup guide |
| `tests/test_ollama_provider.py` | NEW: 14 unit tests covering completion, tool calls, error mapping, flag filtering |
| `tests/test_provider_registry.py` | Updated chain assertions to allow `local/`; new tests for enabled/disabled flag |
| `CLAUDE.md` | Updated free chain table; added setup instructions |

**Test result: 270 passed.**

---

### 2026-04-11 — Session 4: Ollama PATH fix + context injection + session memory wiring

**Goal:** Fix Ollama not-found on Windows desktop app install; wire existing memory/metrics
infrastructure into the production pipeline; inject repo context into agent system prompts.

**Problem 1 — Ollama not on PATH after desktop app install:**
Windows desktop app installs to `%LOCALAPPDATA%\Programs\Ollama\ollama.exe` but doesn't add
itself to PATH. The setup script used `shutil.which("ollama")` → always failed.
Fix: added `_find_ollama_exe()` which checks PATH first, then the known Windows install location.
All subprocess calls now use the resolved full path.

**Problem 2 — Memory/metrics infrastructure existed but was never wired in:**
`orchestrator/memory.py` and `orchestrator/session_metrics.py` were fully built in session 1
but only used in `scripts/arena_drive.py`. Every production run (via Telegram) started cold with
zero memory context. Agents never knew what previous sessions had accomplished.

**Problem 3 — Agents start blind every session:**
`_inject_workspace_context` only injected the workspace root path. No tech stack, no directory
structure, no recent commits. Agents wasted 5-15 tool calls on orientation before they could
do real work. On models with tight tool budgets (review: 8 calls), this consumed most of the budget.

**What was changed:**

| File | Change |
|------|--------|
| `scripts/setup_local_model.py` | Added `_find_ollama_exe()` — checks PATH then Windows default install location; all subprocess calls use resolved path |
| `orchestrator/repo_map.py` | NEW: `build_repo_map(workspace)` — detects tech stack from manifest files, builds compact directory tree, pulls recent git log. ≤1500 chars. Synchronous, never raises. |
| `orchestrator/agent_runner.py` | `_inject_workspace_context` now injects repo map + workspace-specific session memory alongside the workspace path. Added `_record_session_to_memory()` helper called at end of every `execute_task_list` regardless of outcome. |
| `orchestrator/main.py` | Added `stats` CLI subcommand: `python orchestrator/main.py stats` — prints recent session outcomes, pass rate, models used |

**What agents now see in their system prompt (in addition to before):**
```
**Tech stack:** Python (pyproject.toml)
**Workspace layout:**
  agents/  (prompts)
  bridge/  (__init__.py, bot.py, ...)
  orchestrator/  (agent_runner.py, memory.py, ...)
  ...
**Recent commits:**
  e1b1ab1 feat: add local Ollama fallback as ultimate free chain entry
  7c3a7c4 fix: handle 404s and 429s properly on free OpenRouter tier
  ...
## Recent harness sessions (memory)
- [2026-04-11] PASS [PASS]: "add retry decorator to utils/retry.py"
    models: deepseek-chat-v3-0324
```

**Test result: 270 passed.**

**Local model smoke test result:**
```
[+] Smoke test passed — model replied: 'Ready'
[+] Tool-call test passed — called 'add' with args {"a":7,"b":3}
```

---

## What to do next (ordered by impact)

### Immediate (next session)

1. **Run the local model setup** on your machine:
   ```
   python scripts/setup_local_model.py
   ```
   This will install Ollama (if needed), start the server, pull mistral-nemo, and run a smoke test.

2. **Run an arena session** to empirically test the full chain (cloud + local fallback):
   ```
   python scripts/arena_drive.py "Add a retry decorator to utils/retry.py with exponential backoff"
   ```
   Watch which model gets used. If deepseek returns 404, check the model ID against openrouter.ai/models.

3. **Validate DeepSeek model ID** — `deepseek/deepseek-chat-v3-0324:free` is the expected
   OpenRouter model string. If this 404s, try `deepseek/deepseek-chat-v3-0324` or `deepseek/deepseek-v3-0324:free`.

3. **Add CCL unit tests** — currently zero coverage on the conversational layer:
   - Test workspace fast-path detection
   - Test retry state machine (pending_workspace_retry → _RETRY_RE → retry)
   - Test path validation in _handle_workspace_response

### Medium-term

4. **Architect agent (lightweight version)** — add before feature/test/review:
   - Reads the 5-10 most relevant files in the workspace
   - Produces a structured plan: "Files to modify: X, Y, Z. Approach: ..."
   - Feature agent receives this plan as additional context in system prompt
   - This is the single highest-impact change for code quality
   - Use the task_planner chain (smaller model, JSON output)

5. **Cancellation tokens** (from ROADMAP priority #2):
   - `CancellationToken` per session, checked at top of `_run_agentic_loop`
   - "CANCEL" in Telegram → set token → agent stops cleanly at next iteration
   - Without this, "hung" sessions require a full process restart

6. **Filesystem checkpoints** (from ROADMAP priority #3):
   - Write `workspaces/<session_id>/checkpoint.json` after every tool call
   - On startup, scan for incomplete sessions and offer to resume
   - Currently a crash mid-task = lost work

7. **Better review agent feedback loop**:
   - After VERDICT: NEEDS_CHANGES, the review output contains specific issues
   - These should be passed as targeted context to the feature agent on the next pass
   - Currently the feature agent re-runs from scratch with only the original task

8. **Auto-run tests after feature agent**:
   - In `before_run` hook: install deps, checkout branch
   - In `after_run` hook: run `pytest -x -q`, capture output
   - Pass test failures as additional context to the review agent
   - This closes the feedback loop without human involvement

---

## Known failure modes and mitigations

| Failure | Symptom | Mitigation |
|---------|---------|-----------|
| Free model doesn't support tool calling | Agent runs 20 iterations with no tool calls, then "max_iterations_reached" | Chain falls back to next model. Fix: test each model's tool use capability in arena before making it primary |
| Free model rate limit (429) | RATE_LIMIT_RETRIES exhausted, fallback to next model | Already handled in agent_runner. Increase RATE_LIMIT_RETRIES in heavy sessions |
| Task planner returns invalid JSON | Fallback to single `feature` task with raw message as description | Already handled. Edge case: task description might contain workspace paths that confuse the feature agent |
| Worktree already exists from crashed session | `git worktree add` fails | Already handled: falls back to `git worktree add branch` (without -b). But if that also fails, falls back to direct path use |
| Model returns tool call with wrong JSON schema | `KeyError` in agent_runner tool dispatch | `tools/` callables should validate inputs defensively. Currently they trust the schema |

---

## Architecture decisions log

| Decision | Rationale | Date |
|----------|-----------|------|
| Free-tier only for all agent calls | User constraint: no paid credits. All models use `openrouter/*:free` | 2026-04-11 |
| CCL fast-path before LLM | Free models too unreliable for JSON parsing; structured inputs don't need LLM | 2026-04-11 |
| Workspace pre-validation in CCL (not router) | Router only knows about failures after workspace_manager.setup() fails. CCL can intercept before the call and save retry state. | 2026-04-11 |
| File-based session memory (JSONL) | No vector DB dependency. Small corpus (tens of sessions). Simple recency lookup is sufficient for now. | 2026-04-11 |
| task_planner uses smaller model than agents | CCL/task_planner only need JSON output, no tool calling. Smaller models (qwen3-30b) are faster and just as reliable for this narrow task. | 2026-04-11 |

---

## Open questions

1. **Does llama-4-maverick:free support OpenRouter's tool-calling format?**
   Need empirical test. If not, move qwen3-235b:free to primary position.

2. **Should the architect agent be a new agent type or a pre-planning step inside TaskPlanner?**
   Arguments for TaskPlanner: simpler, one fewer LLM call round-trip.
   Arguments for separate agent: can read workspace files, has its own context and system prompt.

3. **Is the 20-iteration limit per agent too low for complex tasks?**
   Arena sessions show complex feature tasks sometimes hit this limit.
   Consider per-agent configurable limits in agents.yaml.

4. **Should CCL workspace validation also check git status?**
   If a workspace exists but has uncommitted changes from a crashed previous session,
   the new session might conflict. Currently we just create a new worktree branch.
   Worktrees are isolated so this shouldn't matter in practice.
