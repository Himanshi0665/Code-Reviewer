# Progress

## Current status
- **Done:** Sub-phase 0.2 (Configuration)
- **Next:** Sub-phase 0.3 (Logging)

## Open questions
- **For Sub-phase 1.1:** should `analysis_server` import `reviewer/config.py`, or read
  `WORKSPACE_DIR` on its own to stay independent of the reviewer (D3)? Not decided yet.

## Sub-phase 0.2: Configuration (done)
What works now:
- `reviewer/config.py`: `Settings` (pydantic-settings) with every key from Section 7.
  - **No key is required at load time.** Every key has a default, so anything (e.g. the
    Code Analysis server) can load settings without GitHub tokens.
  - `settings.require("KEY")` returns the value or raises `ConfigError("Missing required setting: KEY (add it to .env)")`.
    Each feature calls it when it runs: `GITHUB_READ_TOKEN` in fetch_pr, `LLM_MODEL` and the
    API key in the LLM factory, `GITHUB_WRITE_TOKEN` in the publisher (only when not dry-run).
  - `settings.require_llm_api_key()` requires `GROQ_API_KEY` or `GEMINI_API_KEY` depending on `LLM_PROVIDER`.
  - `load_settings()` turns invalid values (bad provider, `MAX_AGENT_ROUNDS < 1`, bad
    `owner/repo`, unknown key in `.env`) into a short `ConfigError`. It never includes input values.
  - Tokens and keys are `SecretStr`: hidden in `repr()`/logs; read with `.get_secret_value()`.
  - `ALLOWED_REPOS` is comma-separated (`NoDecode` + validator). Empty `KEY=` in `.env` means "use the default".
- `.env.example` with every key, no real values.
- `tests/test_config.py`: 18 tests passing.
- `.claude/settings.json`: Claude Code commit/PR attribution turned off for this project.

Open problems: none.

## Sub-phase 0.1: Project skeleton (done)
What works now:
- Python 3.12.16, installed and managed by uv (`.python-version` = `3.12`).
  The old system Python 3.12 entry (`D:\Program Files\Python312`) is broken; uv does not use it.
- `pyproject.toml`: project `code-reviewer`, `requires-python = ">=3.12,<3.13"`,
  hatchling build backend packaging `analysis_server` and `reviewer` (installed editable by `uv sync`).
- Dependencies (minimum versions only, exact pins come in 0.5):
  mcp, langgraph, pydantic, pydantic-settings, httpx, bandit, ruff; dev: pytest.
  `uv.lock` records the exact resolved versions.
- Folder structure from Section 8 (packages have empty `__init__.py`; empty folders have `.gitkeep`).
- `.gitignore` ignores `.env`, `workspace/`, `.venv/`, caches and build output. Verified with `git check-ignore`.
- `git init` on branch `main`. Nothing committed yet.

Open problems: none.

## Versions & Docs Checked
(To be filled in Sub-phase 0.5.)
