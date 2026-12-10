# Progress

## Current status
- **Done:** Phase 0 (Sub-phases 0.1–0.5)
- **Next:** Sub-phase 1.1 (Schemas, path safety and `read_code`)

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
Checked on 2026-12-11 (Sub-phase 0.5). Re-check before starting the phase that uses each item.

### Pinned versions (`pyproject.toml`, exact `==`)
| Package | Version | Notes |
|---|---|---|
| mcp | 2.3.0 | Pulls in `mcp-types` 2.3.0 (always equal to the mcp version; do not pin it separately) |
| langgraph | 1.3.2 | |
| pydantic | 2.14.4 | |
| pydantic-settings | 2.16.4 | |
| httpx | 0.29.0 | For the publisher (6.4). Note: mcp 2.x itself uses `httpx2` |
| bandit | 1.9.4 | |
| ruff | 0.17.7 | |
| pytest (dev) | 9.2.0 | |
| hatchling (build) | 1.33.0 | |

All were the latest releases on 2026-12-11. `uv.lock` pins all 71 packages with hashes.
Tools: Python 3.12.16 (uv-managed), uv 0.13.14.
**pip-audit 2.10.1** (via `uvx`, on `uv export` of the locked versions, 70 packages): **No known vulnerabilities found.**

### MCP Python SDK 2.3.0 (for Phases 2 and 3.5)
Docs: https://py.sdk.modelcontextprotocol.io/ (whats-new, migration, get-started, testing, run, client/transports, troubleshooting). Key imports below were confirmed against the installed package.
- **2.x renamed a lot; 1.x tutorials are wrong.** `FastMCP` is now **`MCPServer`**
  (`from mcp.server import MCPServer`); `from mcp.server.fastmcp import FastMCP` fails (confirmed).
- Low-level server: `from mcp.server import Server`, handlers passed as `on_list_tools=` / `on_call_tool=` (no decorators in 2.x).
- `mcp.run()` defaults to the **stdio** transport. Inspector: `uv run mcp dev server.py`.
- Client: `from mcp import Client, StdioServerParameters`; `async with Client(params) as client:`,
  then `client.list_tools()` / `client.call_tool(name, args)` (returns `.content`, `.structured_content`, `.is_error`).
- **In-memory testing:** `Client(server_object)` connects to a server without a subprocess (for 2.4).
  `create_connected_server_and_client_session` was removed.
- Other changes: snake_case fields (`input_schema`, `is_error`); `McpError` became `MCPError`; tool exceptions
  in the low-level server become sanitized `-32603` errors (not `is_error=True` results); timeouts are float seconds.
- Logging: stdout is the protocol channel; use `logging` (stderr). **Note for 2.1:** `MCPServer(log_level=...)`
  calls `logging.basicConfig()`. Check how this interacts with our `setup_logging()`.
- A stdio client passes the child process only a small allow-listed environment plus what is given in `env=` (matters for passing `WORKSPACE_DIR` and tokens in 3.5).

### LangGraph 1.3.2 (for Phases 4 and 6)
Docs: https://docs.langchain.com/oss/python/langgraph/ (overview, graph-api, interrupts, persistence, checkpointers). Imports confirmed against the installed package.
- `from langgraph.graph import StateGraph, START, END`; `add_node`, `add_edge`, then `compile()` before `invoke()`.
  State can be a TypedDict, dataclass or Pydantic model.
- Nodes can be sync or async (`invoke` / `ainvoke`).
- Human-in-the-loop: `from langgraph.types import interrupt, Command`. Needs a **checkpointer** and a
  `thread_id` in the config. Resume with `graph.invoke(Command(resume=value), config)`.
  **On resume the node restarts from the beginning**, so code before `interrupt()` runs again.
- Dev checkpointer: `from langgraph.checkpoint.memory import InMemorySaver` (not persistent).
  SQLite needs the separate `langgraph-checkpoint-sqlite` package (not installed).
- No 0.x→1.x migration page was found.

### GitHub official MCP server (for Phase 3)
Docs: https://github.com/github/github-mcp-server (README, releases, docs/remote-server.md, docs/server-configuration.md).
- **Latest release: v2.3.0** (24 Nov 2026). Pin this version when installing in 3.2 (Security Model #12).
- Ways to run: **remote** (hosted by GitHub, `https://api.githubcopilot.com/mcp/`, OAuth or PAT as Bearer header);
  **local** via Docker image `ghcr.io/github/github-mcp-server`, prebuilt release binaries, or `go build`
  (`github-mcp-server stdio`, PAT in `GITHUB_PERSONAL_ACCESS_TOKEN`). Choice is made in 3.1.
  (Docker here would only run GitHub's server, not this project's code; confirm in 3.1 against the "no Docker" scope rule.)
- **Read-only:** local `--read-only` / `GITHUB_READ_ONLY=1`; remote `/readonly` URL suffix or `X-MCP-Readonly: true`.
  Read-only wins over all other settings.
- **Toolsets:** local `--toolsets` / `GITHUB_TOOLSETS` (default: context, issues, pull_requests, repos, users);
  single tools with `--tools` / `GITHUB_TOOLS`; `--exclude-tools` to remove some.
- PR reading: one tool **`pull_request_read`** (toolset `pull_requests`) with a `method`: `get`, `get_diff`,
  `get_files`, `get_status` (CI combined status), `get_check_runs`, and more. (Method list from a summary, not verbatim.)
- Security: `--lockdown-mode` filters public-repo content from authors without push access
  ("a best-effort content filter, not a security boundary").
- Not checked: prebuilt binary file names, the OAuth login doc.

## Phase 0 summary
Project skeleton (uv, Python 3.12, hatchling), configuration with use-time `require()`, stderr logging
with credential redaction, pytest config, sample project with planted issues, pinned versions, clean
pip-audit. 37 tests passing.

## Next steps
- Phase 1, Sub-phase 1.1: schemas, path safety (symlinks resolved, D16) and `read_code`.
  First decide the open 1.1 question above (analysis_server and `reviewer` config/logging).
