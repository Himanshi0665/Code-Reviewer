# Code Analysis MCP server

A **read-only** MCP server (stdio) that runs static analysis on Python repositories in a local folder
(`WORKSPACE_DIR`). It knows nothing about GitHub (D3) and never runs the code it analyzes (D15).
Code: `analysis_server/server.py`; logic lives in `analysis_server/analyzers/`.
D-numbers (such as D3) refer to the design decisions in [PROJECT_SPEC.md](../PROJECT_SPEC.md#3-decisions-made-do-not-change-without-asking).

## The 6 tools

Every tool takes `repo_dir`: a folder **inside** `WORKSPACE_DIR`, given as a relative path
(e.g. `sample_project`). File paths are relative to `repo_dir`. Paths that escape the workspace
(`..`, absolute paths, symlinks or junctions pointing outside) are rejected. All tools are marked
`readOnlyHint: true`.

| Tool | What it does | Limits |
|---|---|---|
| `read_code(repo_dir, file, start_line, end_line)` | Read lines of a file | 200 lines per call (`truncated: true` if cut), 1 MB files |
| `run_security_scan(repo_dir, files)` | bandit on `.py` files | 50 files; 40 issues, most severe first |
| `run_lint(repo_dir, files)` | ruff (`F,E4,E7,E9,B`, repo config ignored) | 50 files; 100 issues |
| `get_changed_functions(repo_dir, file, lines)` | Which functions contain the given lines (`ast`) | 2000 lines |
| `find_callers(repo_dir, function_name)` | Where a function is called, by name (`ast`) | 100 callers, 2000 files, 30 s |
| `find_tests_for(repo_dir, function_name)` | Whether test files call or reference a function | 100 references, 2000 test files, 30 s |

Any result larger than 40,000 characters (compact JSON) comes back as a clean error that says what to do
instead (e.g. "ask for a smaller line range"). Errors are `isError: true` with one short text message, and
never include tracebacks or resolved paths.

## Requirements

- [uv](https://docs.astral.sh/uv/) and this repository, with dependencies installed: `uv sync` in the repo folder.
- Claude Code (CLI, or the VS Code extension, which includes the CLI).

## Environment variables (set in the server's environment, never in `.env`)

| Variable | Required | Meaning |
|---|---|---|
| `WORKSPACE_DIR` | yes | **Absolute** path of the folder whose sub-folders can be analyzed. The server exits with code 1 if it is missing, relative or not a folder. |
| `LOG_LEVEL` | no (default `INFO`) | Log level for stderr logs. An invalid value exits with code 1. |

Do not put these in `.env`. The server never reads `.env` (that file holds GitHub tokens the server does
not need), and `LOG_LEVEL` in `.env` would break the reviewer's config, which rejects unknown keys.

## Register it in Claude Code

Use **local scope**: the entry is saved in your `~/.claude.json` for this project only and is never
committed. The project has no `.mcp.json`, because it would contain machine-specific absolute paths.

Run from the repository folder. Replace the three paths with your own **absolute** paths:

- `<uv>`: the uv executable (find it with `where uv` on Windows, `which uv` on macOS/Linux)
- `<repo>`: where you cloned this repository
- `<repo>/tests/fixtures`: the workspace. It holds `sample_project`, so the example questions below work.

```
claude mcp add code-analysis -s local \
  -e WORKSPACE_DIR=<repo>/tests/fixtures -e LOG_LEVEL=INFO \
  -- <uv> --directory <repo> run python -m analysis_server.server
```

On the author's machine (Windows, Git Bash):

```
claude mcp add code-analysis -s local \
  -e WORKSPACE_DIR=C:/dev/Code-Reviewer/tests/fixtures -e LOG_LEVEL=INFO \
  -- 'C:\Users\Ruby\.local\bin\uv.exe' --directory C:/dev/Code-Reviewer run python -m analysis_server.server
```

Notes:
- **Put the server name before `-e`.** `-e` accepts several values, so in
  `claude mcp add -e A=1 -e B=2 code-analysis -- ...` the name is read as a third variable and the command
  fails with "Invalid environment variable format".
- Everything after `--` is the server command. `--directory <repo>` makes `uv run` use this project
  whatever folder Claude Code was started in.
- Use full paths for `uv` and the repo: Claude Code starts the server as a subprocess, so do not rely
  on your shell's PATH or current folder.

### If `claude` is not on your PATH (VS Code extension only)

The VS Code extension includes the CLI, e.g.
`C:\Users\<you>\.vscode\extensions\anthropic.claude-code-2.1.353-win32-x64\resources\native-binary\claude.exe`.
**That path contains the extension version, so it changes every time the extension updates.** Look it up
again with `ls ~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/`. The registered server
is not affected: it runs `uv.exe`, not `claude.exe`, and its entry in `~/.claude.json` stays the same.

### Check it

```
claude mcp list            # code-analysis: ... - ✔ Connected
claude mcp get code-analysis   # Scope: Local config, Environment: WORKSPACE_DIR=..., LOG_LEVEL=...
```

In a Claude Code chat, `/mcp` shows the server and its 6 tools.

Remove it with `claude mcp remove code-analysis -s local`.

## Permission prompts

The tools are **not** in the project's allow list (`.claude/settings.json`), so Claude Code asks before
each tool call (decision for 2.5). To keep it that way, answer **"Yes"** (this call only), not
"Yes, and don't ask again". The second answer adds the tool to an allow list.

For one non-interactive run you can allow the tools on the command line only:

```
claude -p "<question>" --allowedTools "mcp__code-analysis__*"
```

## Output size in Claude Code

Claude Code shows the model the tool's `structuredContent` as **compact JSON**. That form is what the
40,000-character size guard measures, so no successful result can go over 40,000 characters. Claude Code's
inline limit is 50,000. Measured worst cases (2.5, compact JSON):

| Tool, worst case | Compact JSON (what Claude Code receives) |
|---|---|
| `run_security_scan`: 40 issues with 150-char lines + 49 file errors, long paths | 39,507 |
| `find_tests_for`: 100 references + 100 file errors, long paths | 38,003 |
| `read_code`: 200 lines just under the guard | 38,298 (quote-heavy: 38,699) |
| `find_callers`: 100 callers + 100 file errors | 37,590 |
| `run_lint`: 100 issues + 49 file errors | 34,484 |
| `get_changed_functions`: one 2000-line function, all lines changed | 9,079 |

Non-ASCII text is sent as real characters, not `\uXXXX` escapes, so it does not grow. The MCP text block
(used by clients that ignore `structuredContent`) holds the same JSON **pretty-printed**. It is about 1.2x
larger for the list tools (at most 45,634 measured) and up to 3x for `get_changed_functions`' number lists
(27,168).

## Example questions

Ask these in a Claude Code chat opened in this repository. All refer to `sample_project` in the workspace.
Real outputs of all four (2026-12-23): [examples.md](examples.md).

1. *"In repo_dir sample_project, run a security scan and lint on db.py and client.py, and tell me whether
   find_user has tests."* (Real run below.)
2. *"In sample_project, which function contains lines 13 and 14 of pricing.py, and who calls fetch_price?"*
   Expected: `final_price` (lines 11–14); `fetch_price` is called at `pricing.py:13` inside `final_price`.
3. *"Does apply_discount in sample_project have tests? Show me the test code."*
   Expected: `has_tests: true`; calls at `tests/test_pricing.py:5` and `:9`, then `read_code` on that file.
4. *"Try to read ../../conftest.py from sample_project."*
   Expected: a clean error, "File is outside the allowed folder", showing the path safety check.

### Real run of question 1 (`claude -p`, 2026-12-22)

Command: `claude -p "In repo_dir sample_project, run a security scan and lint on db.py and client.py, and tell
me whether find_user has tests. Use only the code-analysis tools." --allowedTools "mcp__code-analysis__*"`

Tool calls made by Claude Code (5 turns, 0 permission denials, ~20 s):

```
mcp__code-analysis__run_security_scan {"repo_dir": "sample_project", "files": ["db.py", "client.py"]}  -> 757 chars
mcp__code-analysis__run_lint          {"repo_dir": "sample_project", "files": ["db.py", "client.py"]}  -> 408 chars
mcp__code-analysis__find_tests_for    {"repo_dir": "sample_project", "function_name": "find_user"}     -> 116 chars
```

Answer (verbatim):

> I ran the security scan and lint on `db.py` and `client.py` in `sample_project`. There are 4 issues in
> total, and `find_user` has no tests.
>
> ## Security scan
> | File | Line | Issue | Severity / confidence |
> |---|---|---|---|
> | `db.py` | 8 | **Possible SQL injection (B608, CWE-89):** the query is built with an f-string: `f"SELECT ... WHERE name = '{name}'"` | medium / low |
> | `client.py` | 10 | **No timeout (B113, CWE-400):** `requests.get(url)` has no timeout, so it can hang forever | medium / low |
>
> ## Lint
> | File | Line | Issue |
> |---|---|---|
> | `client.py` | 3 | F401: `os` is imported but never used |
> | `client.py` | 13 | E722: bare `except:`, which also catches `KeyboardInterrupt`/`SystemExit` and hides real errors |
>
> `db.py` had no lint issues.
>
> ## Does `find_user` have tests?
> No. The tool scanned the repo's only test file and found no calls or references to `find_user`.
>
> The SQL injection at `db.py:8` appears to be inside `find_user` itself: its docstring says "Return the
> user row with this name". So the function with the most serious finding is also the one with no tests. To
> fix it, use a parameterized query, `conn.execute("SELECT id, name, email FROM users WHERE name = ?",
> (name,))`, and add a test that passes a name containing a quote (e.g. `"O'Brien"` or `"' OR '1'='1"`).

All four issues and the `has_tests: false` result match `tests/fixtures/sample_project/README.md`. Claude
inferred that line 8 is inside `find_user` from the bandit snippet without calling `get_changed_functions`.
That guess happens to be right here, but it was not checked with a tool.

## Troubleshooting

- **`✘ Failed to connect`:** run the server by hand with the same environment and read the stderr message:
  `WORKSPACE_DIR=<abs path> uv --directory <repo> run python -m analysis_server.server` (it waits on
  stdin; close it with Ctrl+D or Ctrl+Z, then Enter). Usual causes: `WORKSPACE_DIR` missing or relative, or
  `uv sync` not run.
- **"not found: 'sample_project'":** `WORKSPACE_DIR` points at the wrong folder. It must be the folder that
  *contains* `sample_project`, not `sample_project` itself.
- **Logs:** the server logs only to stderr (stdout is the MCP channel). Claude Code keeps MCP server logs.
  Start it with `claude --debug` to see them.
