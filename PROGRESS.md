# Progress

## Current status
- **Done:** Sub-phase 0.4 (Test setup and sample project)
- **Next:** Sub-phase 0.5 (Docs check and version pinning)

## Open questions
- **For Sub-phase 1.1:** should `analysis_server` import from `reviewer` (`reviewer/config.py`
  for `WORKSPACE_DIR`, `reviewer/logging_setup.py` for logging), or have its own small
  versions to stay independent of the reviewer (D3)? Not decided yet.
- **For Sub-phase 1.3:** ruff looks for config (`pyproject.toml`, `ruff.toml`) in parent
  folders of the files it checks. If we add `[tool.ruff]` to our `pyproject.toml`, it could
  change how ruff analyzes the sample project (and maybe checkouts in `WORKSPACE_DIR`).
  Decide how `run_lint` controls which config ruff uses. For now, our own code is linted with
  `uv run ruff check reviewer analysis_server tests --exclude tests/fixtures`.

## Sub-phase 0.4: Test setup and sample project (done)
What works now:
- pytest config in `pyproject.toml` (`[tool.pytest]`, native TOML, pytest 9+): `testpaths = ["tests"]`,
  `norecursedirs` skips `fixtures` (the sample code is never collected or run), `-ra`.
- `tests/fixtures/sample_project/`: `db.py`, `client.py`, `pricing.py`, `tests/test_pricing.py`.
  Planted issues, confirmed by running bandit and ruff: B608 (`db.py:8`), B113 (`client.py:10`),
  F401 (`client.py:3`), E722 (`client.py:13`). `apply_discount` has tests; `find_user`,
  `fetch_price`, `final_price` do not. `final_price` calls `fetch_price` (cross-file) and `apply_discount`.
  Full list in the fixture's `README.md`.
- `tests/test_sample_project.py`: the fixture's files exist and parse with `ast` (never imported).
- 37 tests passing.

## Sub-phase 0.3: Logging (done)
What works now:
- `reviewer/logging_setup.py`: `setup_logging(level="INFO")` sends all logs to **stderr**
  (never stdout) with the format `time LEVEL logger.name: message`.
  Safe to call twice: replaces only its own handler.
- `RedactingFormatter` replaces credentials with `[REDACTED]` in the final log text,
  including tracebacks: GitHub tokens (`ghp_`, `github_pat_`, `gho_`, `ghu_`, `ghs_`, `ghr_`,
  prefixes from GitHub's token-formats docs), Groq `gsk_`, Gemini `AIza`, `Bearer <token>`,
  and credentials in URLs (`https://user:token@host`). Patterns only, not exact values.
- `tests/test_logging.py`: 14 tests (32 total passing). Proof of stderr-only uses a real subprocess.
- Lesson: in tests, call `setup_logging()` in the test body, not a fixture. pytest's `capsys`
  stream is active only during the test body, and the handler stores `sys.stderr` when created.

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
