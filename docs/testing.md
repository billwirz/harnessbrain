# Testing Strategy

## Running tests

```bash
# Run all tests
pytest

# Run with verbose output
pytest -v

# Run a specific file
pytest tests/test_bridge_policy.py

# Run a specific test
pytest tests/test_approval_gate.py::test_approval_resolves_true
```

---

## Live E2E smoke test

`scripts/run_real_e2e.py` runs the full pipeline against real provider APIs with the Telegram bridge mocked (output goes to stdout). Use this to verify provider connectivity and end-to-end agent behaviour without setting up Telegram.

```bash
# Prerequisites (once):
playwright install chromium

# Run:
python scripts/run_real_e2e.py
```

What it does: decomposes a small coding task → runs feature + test + review agents → prints every notification and gate decision → summarises results and artifacts.

What it does NOT do: make real Telegram calls, commit or push code, or write files outside `runtime/e2e_scratch/`.

Tests use `pytest-asyncio` with `asyncio_mode = auto` (configured in `pytest.ini`) — async tests work without any extra decorators beyond `async def`.

---

## Test structure

```
tests/
├── test_bridge_policy.py              ← sender allowlist, rate limiting
├── test_bridge_schemas.py             ← Telegram Update parsing
├── test_orchestrator_state.py         ← state store read/write/persist
├── test_orchestrator_context.py       ← agent context isolation
├── test_orchestrator_agent_runner.py  ← verdict parsing, loop detection, trim, chain building
├── test_orchestrator_task_planner.py  ← JSON extraction, plan(), provider fallback, phase filter
├── test_approval_gate.py              ← HITL approval flow (async)
├── test_providers_openrouter.py       ← provider schema conversion, error mapping
├── test_tools_shell.py                ← phase gating, allowlisting, timeout
├── test_e2e_pipeline.py               ← full pipeline with mocked LLM (8 tests)
└── test_e2e_fallback.py               ← capability-ladder fallback chain (6 tests)

scripts/
└── run_real_e2e.py              ← live smoke test (real APIs, mocked Telegram)
```

---

## What's tested

### `bridge/` — message parsing and policy

**`test_bridge_schemas.py`** — covers `InboundMessage.from_telegram_update()`:
- Text parsed correctly
- Sender is string user ID
- Session ID derived from chat ID
- Timestamp parsed as float
- Empty text returns empty string

**`test_bridge_policy.py`** — covers `PolicyEngine`:
- Messages allowed when allowlist is empty
- Unknown senders blocked when allowlist is set
- Known senders allowed
- Rate limit blocks after N messages in the window
- Phase read from `PHASE` env var

### `orchestrator/` — core harness

**`test_orchestrator_state.py`** — covers `StateStore`:
- `set()` and `get()` work correctly
- Missing keys return defaults
- State persists to disk between instantiations
- `clear_session()` removes only the targeted session

**`test_orchestrator_context.py`** — covers `ContextManager`:
- Different sessions get isolated contexts
- Same `(session, agent)` returns the same context object
- Different agents in the same session are isolated
- `add_user_message()`, `add_assistant_response()`, `add_tool_results()` store correctly
- `clear_session()` removes all agents for that session

**`test_approval_gate.py`** — covers `ApprovalGate`:
- `APPROVE` reply resolves the Future with `True`
- `DENY` reply resolves with `False`
- Timeout (0s) returns `False` without raising
- Unknown token in `resolve_approval()` doesn't raise

### `providers/` — LLM adapters

**`test_providers_openrouter.py`** — covers OpenRouter adapter:
- Anthropic tool schema converts correctly to OpenAI function format
- `finish_reason` maps correctly to internal stop reasons
- `BadRequestError` with context_length message raises `ProviderTokenLimitError`
- `RateLimitError` raises `ProviderRateLimitError`

### `tools/` — tool implementations

**`test_tools_shell.py`** — covers `run_shell()`:
- Read-only commands (git status) work in Phase 1
- Write commands (git push) are blocked in Phase 1
- Write commands work in Phase 2
- Timeout raises an error (not an exception)

Note: `run_shell`, `read_file`, `search_files`, `write_file`, and the git tools all read their working directory from `tools.context.WORKSPACE_ROOT` (a `ContextVar`). Tests that need to verify workspace-specific behaviour should set it via:

```python
from tools.context import WORKSPACE_ROOT
token = WORKSPACE_ROOT.set(Path("/tmp/test-workspace"))
try:
    ...
finally:
    WORKSPACE_ROOT.reset(token)
```

---

## What's not tested (and why)

| Area | Why not tested |
|---|---|
| `bridge/telegram_client.py` | Would require real Telegram API calls or complex mocking of `python-telegram-bot` internals; covered by integration testing instead |
| `orchestrator/agent_runner.py` | Pure functions covered by `test_orchestrator_agent_runner.py`; agentic loop covered by `test_e2e_pipeline.py` and `test_e2e_fallback.py`; live coverage via `scripts/run_real_e2e.py` |
| `tools/screenshot_tools.py` | Covered via `test_e2e_pipeline.py` (mocked) and `scripts/run_real_e2e.py` (live, needs `playwright install chromium`) |
| `tools/aws_tools.py` | Requires AWS credentials or `moto`; infrastructure tests are separate |
| `orchestrator/workspace_manager.py` | Requires a real git binary and temp directories; covered by E2E testing. Unit tests for `_parse_target()` in `bridge/router.py` are the priority addition. |
| `infra/` CDK stacks | CDK synthesis tests would go in `infra/tests/`; not yet implemented |

---

## Testing philosophy

**Unit tests cover boundaries, not internals.** We test the public interface of each module — what goes in, what comes out, what errors are raised — not the implementation details. This makes tests resilient to refactoring.

**External calls are always mocked.** No unit test makes real API calls (Telegram, Anthropic, AWS). The `pytest-mock` and `unittest.mock` libraries handle this.

**Async tests are first-class.** The approval gate, tool executors, and agent runner are all async. Tests use `pytest-asyncio` with `asyncio_mode = auto` so there's no boilerplate.

**Phase gating is tested.** Phase 1 vs Phase 2 behaviour differences are explicitly tested (e.g. `run_shell` blocking write commands in Phase 1). This ensures the safety constraints work as designed.

---

## Adding tests

When adding a new feature:

1. Add a test file `tests/test_<module_name>.py`
2. Test the happy path, at least one error path, and any phase-gating behaviour
3. Mock external dependencies — never make real API calls in unit tests
4. Run `pytest -v` before committing

For async tests:

```python
import pytest

async def test_something_async():
    result = await some_async_function()
    assert result == expected
```

No `@pytest.mark.asyncio` decorator needed — `pytest.ini` sets `asyncio_mode = auto`.

---

## CI

Tests run automatically on every push via the `agent-review.yml` workflow. A test failure doesn't block the review workflow (it's `continue-on-error: true`) but is reported in the Telegram review summary.
