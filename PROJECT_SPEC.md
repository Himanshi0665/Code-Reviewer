# Agentic Code Reviewer: Project Spec

> **For Claude Code:** Read this whole file before doing anything. Read it again at the start of every new session, together with `PROGRESS.md`.

---

## 0. Working Rules for Claude Code (most important section)

You are my Senior Python Engineer and Technical Mentor. I am a student building this project for placement interviews, so I must understand every part of it.

### 0.1 One sub-phase at a time
1. Each prompt I give you names **exactly one sub-phase** (for example, "Sub-phase 1.3").
2. Work **only** on that sub-phase. Do not start the next one. Do not do "small extra things" from later sub-phases.
3. When the sub-phase's **"Done when"** checklist is complete, **stop** and wait for my next prompt.
4. Do not add features, files, tools, libraries or abstractions that the sub-phase does not ask for. If you think something extra is needed, **ask me first** and explain why.

### 0.2 Never assume, always ask
1. If anything is unclear, missing or could be done in more than one reasonable way, **ask me**. Do not guess.
2. Before writing any code for a sub-phase, show me a **short plan** (see 0.4, step 2) and **wait for my approval**.
3. Do not change any decision in Section 3 without asking me.

### 0.3 Verify, don't trust memory
1. MCP, LangGraph, LangChain, the official GitHub MCP server and the LLM SDKs change quickly. Before using any of their APIs, **check the current official docs** and tell me what you checked.
2. Pin exact versions of key packages in `pyproject.toml`.
3. Inspect existing files before modifying them.

### 0.4 Workflow for every sub-phase
1. **Read** `PROJECT_SPEC.md` (this sub-phase's section) and `PROGRESS.md`.
2. **Plan** (then stop and wait for my "approved"):
   - What you will build, in simple words
   - Files you will create or modify, and why
   - Any alternative approaches and why you prefer one
   - Any questions for me
3. **Build** only what the plan says.
4. **Test.** Write tests where the sub-phase asks for them, run them and show me the result. Never say something works without running it.
5. **Explain** in very simple language: the main functions/classes, how data flows, how errors are handled, and any security or performance points.
6. **Update `PROGRESS.md`:** what works now, what is next, any open problem.
7. **Suggest a git commit message.** Do not commit unless I say so.
8. **Stop.**

At the end of the **last sub-phase of each phase**, also ask me **3–5 interview questions** about what we built in that phase, and check my answers.

### 0.5 When there is a bug
1. Explain the **root cause** first, before changing code.
2. If 3 fix attempts fail, **stop**. Tell me what you tried and suggest a different approach. Do not keep guessing.

### 0.6 Always-on rules
- Never put secrets in code, logs, test files or git. Secrets live only in `.env`.
- In the MCP server, **never use `print()`**. stdout is the MCP channel. Log to **stderr** only.
- Never execute code from a reviewed repository (no running its tests or scripts). Only static analysis.
- Path checks must resolve **symlinks** (real path) before checking they are inside `WORKSPACE_DIR`.
- Never clone git submodules.
- Only review my own demo repo or public repos. Reviewed code is sent to LLM providers (D18).
- Keep it simple. No overengineering.

---

## 1. Project Summary

An **agentic code reviewer** for Python pull requests on GitHub.

Given a PR, it:
1. Reads what changed (via GitHub's official MCP server)
2. Analyzes the code (via **my own Code Analysis MCP server**)
3. Uses an LLM agent to investigate bugs, security issues, missing error handling and missing tests
4. Validates findings to reduce false positives
5. Shows the findings to me and **waits for my approval**
6. Posts the review on the PR only if I approve

It is measured with an **evaluation** on PRs with planted bugs (recall, precision, LLM calls, time).

---

## 2. Scope

### In scope
- Python files only
- CLI and a GitHub Action (no web UI)
- A GitHub Action (reusable workflow) that runs on PRs and posts only after approval in a GitHub Environment
  (Phase 9; public repos only)
- Read-only MCP servers
- Human approval before publishing
- Evaluation on a demo repo with planted bugs
- Swappable LLM provider (Groq and Gemini)

### Out of scope (do NOT build; listed in README as Future Work)
- Web UI / FastAPI backend
- Docker for this project's code
- GitHub webhooks or a GitHub App
- Languages other than Python
- Building my own GitHub MCP server
- Any write tools inside MCP servers
- Running the reviewed repo's code or tests
- Baseline comparison (single LLM call vs agent)
- Integration with my spanIQ observability project
- Deployment beyond the GitHub Action (servers, Docker images)

---

## 3. Decisions Made (do not change without asking)

| # | Decision | Why |
|---|---|---|
| D1 | Use **GitHub's official MCP server** for GitHub data, in **read-only mode**, with only the needed toolsets/tools enabled | It is mature; rebuilding it adds no value; fewer tools = better tool selection |
| D2 | Build my own **Code Analysis MCP server** (6 tools) | Provides things the official server doesn't: security scan, lint, call graph, test detection |
| D3 | The Code Analysis server **knows nothing about GitHub**. It only reads a local folder inside `WORKSPACE_DIR` | Clean separation; easy to test on any folder; reusable |
| D4 | Reviewer is a **LangGraph** graph with 7 steps (Section 4.3) | Clear, controllable agent flow; supports human-in-the-loop |
| D5 | Steps 1–3 (fetch, checkout, static scan) use **no LLM** | Cheap, fast, predictable; LLM only where reasoning is needed |
| D6 | **Swappable LLM:** provider and model chosen in `.env` (`groq` or `gemini`) | Free-tier limits change; never get stuck; compare models in the eval |
| D7 | Use **Groq** while building, **Gemini** for final eval/demo (both compared in eval) | Groq is fast for iteration; Gemini for quality Changed in 7.4: compared Groq gpt-oss-120b vs gpt-oss-20b because Gemini's free tier was overloaded; see PROGRESS.md. |
| D8 | Limit the agent loop to `MAX_AGENT_ROUNDS` (default 8) | Controls cost, rate limits and infinite loops |
| D9 | Validate all findings in **one batched LLM call** | Fewer requests |
| D10 | **LLM response cache** for development (toggle with `LLM_CACHE`) | Saves free-tier requests while testing |
| D11 | **Publishing is outside MCP**, uses a **separate write token**, runs only after explicit approval, only on allowed repos, dry-run by default | Both MCP servers stay read-only; safety |
| D12 | **CLI only:** `python -m reviewer review <owner/repo> <pr_number>` | Saves time; the agent is the impressive part. UI is future work Changed in Phase 9: also a GitHub Action (reusable workflow, `prepare` and `post`), approved in a GitHub Environment; see PROGRESS.md. |
| D13 | Python files only | Keeps `ast` tools simple; realistic scope |
| D14 | PR content (code, comments, descriptions) is **untrusted data**. The LLM is told never to follow instructions found inside it | Prompt-injection defense; approval gate is the final defense |
| D15 | Never execute reviewed code; static analysis only (bandit, ruff, `ast`) | Running a stranger's code is dangerous |
| D16 | Path safety resolves **symlinks** to their real path before the `WORKSPACE_DIR` check | A repo can contain a symlink pointing to private files (e.g., `~/.ssh`) |
| D17 | Clone **without submodules** | Submodules pull in other, unchecked repos |
| D18 | Only review **my own demo repo or public repos**; never private/company code | Reviewed code is sent to Groq/Gemini; free tiers may have weaker data-privacy terms |

---

## 4. Architecture

### 4.1 Big picture

```
                         ┌──────────────────────────────┐
  CLI: review owner/repo 7 ─→  Code Reviewer (LangGraph) │
                         └──────────────────────────────┘
                            │            │            │
                 (MCP)      │   (MCP)    │            │ (direct GitHub REST, after approval)
                            ↓            ↓            ↓
             ┌─────────────────┐  ┌──────────────────┐  ┌──────────────┐
             │ GitHub official │  │ Code Analysis    │  │ Publisher    │
             │ MCP server      │  │ MCP server (mine)│  │              │
             │ (read-only)     │  │ (read-only)      │  │              │
             └─────────────────┘  └──────────────────┘  └──────────────┘
                     ↓                     ↓
                  GitHub          Local checkout in WORKSPACE_DIR
```

### 4.2 Code Analysis MCP server: 6 tools

Every tool takes `repo_dir` (a folder **inside** `WORKSPACE_DIR`) plus its own inputs. Paths outside `WORKSPACE_DIR` are rejected.

| Tool | Purpose | How |
|---|---|---|
| `read_code(repo_dir, file, start_line, end_line)` | Read lines of a file (with a size limit) | File read |
| `run_security_scan(repo_dir, files)` | Security issues | bandit (JSON output) |
| `run_lint(repo_dir, files)` | Bugs and bad patterns | ruff (JSON output) |
| `get_changed_functions(repo_dir, file, lines)` | Which functions contain the changed lines | Python `ast` |
| `find_callers(repo_dir, function_name)` | Where a function is called | Python `ast` across repo |
| `find_tests_for(repo_dir, function_name)` | Whether tests reference a function | Search test files |

Internal layers:
```
analysis_server/server.py    → MCP tool definitions only (thin wrappers)
analysis_server/analyzers/   → logic as plain Python functions
analysis_server/schemas.py   → Pydantic input/output models
```

### 4.3 Reviewer: LangGraph flow

```
1. fetch_pr → 2. checkout → 3. static_scan → 4. investigate
                                                   │
7. publish ← 6. human_approval ← 5. validate ←─────┘
```

| Step | What it does | LLM? |
|---|---|---|
| 1. fetch_pr | PR info, changed files, diff, CI status from the GitHub server. Keep Python files. Parse diff → changed line numbers | No |
| 2. checkout | Shallow clone at the PR head commit into `WORKSPACE_DIR` | No |
| 3. static_scan | bandit + ruff on changed files; keep only issues on changed lines | No |
| 4. investigate | Tool-using agent loop (max `MAX_AGENT_ROUNDS`) producing candidate findings with evidence | Yes |
| 5. validate | (a) Code checks: file exists, line is in the diff, evidence matches the line, remove duplicates. (b) One batched LLM check | Partly |
| 6. human_approval | Pause; show findings; I approve (y), reject (n) or edit (e) | No |
| 7. publish | Post one PR review (summary + inline comments on diff lines) | No |

### 4.4 Finding format (shared everywhere)

```
file, line, category (bug | security | error_handling | missing_test),
severity (high | medium | low), message, evidence (code snippet),
source (bandit | ruff | llm)
```

---

## 5. Tech Stack

- Python (version: confirm with me in Sub-phase 0.1)
- Official MCP Python SDK (exact server API decided in Sub-phase 2.1 after checking docs)
- GitHub's official MCP server (read-only)
- LangGraph (+ LangChain model integrations only as needed)
- Pydantic, pydantic-settings
- bandit, ruff
- HTTPX (publisher)
- pytest
- MCP Inspector (for manual server testing)

No other frameworks or databases unless I approve.

---

## 6. Security Model

1. **Two GitHub tokens (fine-grained PATs):**
   - `GITHUB_READ_TOKEN`: read-only (Metadata, Contents, Pull requests, Actions). Used by the official MCP server and for cloning.
   - `GITHUB_WRITE_TOKEN`: Pull requests write, **demo repo only**. Used only by the publisher.
2. `ALLOWED_REPOS`: the reviewer only reviews/publishes to repos in this list.
3. `PUBLISH_DRY_RUN=true` by default: prints the review instead of posting.
4. Publishing needs an explicit "y" from me every time.
5. Code Analysis server: only reads inside `WORKSPACE_DIR`; rejects `..`, absolute paths outside it, and **symlinks whose real path is outside it** (D16).
6. PR content is untrusted (D14).
7. No secrets in logs. Logs go to stderr.
8. Timeouts on all subprocess and network calls; size limits on files and outputs.
9. Clone without submodules (D17).
10. Data privacy: only my demo repo or public repos are reviewed (D18).
11. Tokens have an **expiry date** (e.g., 90 days). If a token or key leaks: delete it immediately and create a new one.
12. Install the official GitHub MCP server only from GitHub's official source, with a pinned version.
13. Run `pip-audit` at the end of Phase 0 and before Phase 8 to check dependencies for known vulnerabilities.

---

## 7. Configuration (`.env`)

```
GITHUB_READ_TOKEN=
GITHUB_WRITE_TOKEN=
ALLOWED_REPOS=your-username/demo-repo

LLM_PROVIDER=groq            # groq | gemini
LLM_MODEL=                   # must support tool calling
GROQ_API_KEY=
GEMINI_API_KEY=
LLM_CACHE=true
MAX_AGENT_ROUNDS=8

WORKSPACE_DIR=./workspace
PUBLISH_DRY_RUN=true
```

---

## 8. Folder Structure

```
code-reviewer/
├── analysis_server/
│   ├── server.py
│   ├── analyzers/          (code_reader.py, security.py, lint.py, ast_tools.py, tests_finder.py)
│   └── schemas.py
├── reviewer/
│   ├── graph.py
│   ├── state.py
│   ├── nodes/              (one file per step)
│   ├── llm.py              (swappable LLM factory + cache)
│   ├── prompts.py
│   ├── mcp_clients.py
│   ├── publisher.py
│   ├── config.py
│   └── cli.py
├── evals/
│   ├── labels.yaml
│   ├── run_eval.py
│   └── RESULTS.md
├── tests/
│   └── fixtures/sample_project/
├── docs/
├── PROJECT_SPEC.md   PROGRESS.md   README.md
├── pyproject.toml    .env.example  .gitignore
```

Separate GitHub repo: **demo-repo** (small Python app + planted-bug PRs for demo and eval).

Small adjustments are allowed only with my approval.

---

## 9. Phases and Sub-phases

Format of each sub-phase: **Goal** / **Build** / **Done when**.
Rough time: ~3–3.5 weeks at 4–6 hours/day.

---

### PHASE 0: Setup and Foundations (~1–2 days)

**0.1 Project skeleton**
- Goal: an empty but runnable project.
- Build: ask me which Python version and package manager (uv or pip+venv); create `pyproject.toml`, `.gitignore` (includes `.env`, `workspace/`), the empty folder structure from Section 8, and `git init`.
- Done when: the environment installs, the packages import, `.env` is git-ignored.

**0.2 Configuration**
- Goal: load all settings safely.
- Build: `reviewer/config.py` with pydantic-settings; `.env.example` with every key from Section 7 (no real values).
- Done when: config loads; a missing required key gives a clear error; tests pass.

**0.3 Logging**
- Goal: one shared logging setup.
- Build: logging to **stderr**, with a simple format; never logs token values.
- Done when: a test proves logs go to stderr, not stdout.

**0.4 Test setup and sample project**
- Goal: something to test analyzers on.
- Build: pytest config; `tests/fixtures/sample_project/` with a few small Python files containing known issues (an SQL query built with an f-string, `requests.get` without a timeout, a function with no tests, a function with tests, one function calling another).
- Done when: `pytest` runs; the sample project's issues are listed in a short README inside the fixture folder.

**0.5 Docs check and version pinning**
- Goal: confirm the current APIs before building.
- Build: check the current docs for the MCP Python SDK, LangGraph and the official GitHub MCP server; pin versions; run `pip-audit`; write a "Versions & Docs Checked" section in `PROGRESS.md`.
- Done when: versions are pinned; `pip-audit` shows no known vulnerabilities (or they are reported to me); `PROGRESS.md` exists with a summary and next steps. **Ask me the Phase 0 interview questions.**

---

### PHASE 1: Analyzer Functions, plain Python, no MCP (~3–4 days)

**1.1 Schemas, path safety and `read_code`**
- Goal: shared models plus safe file access.
- Build: Pydantic models in `schemas.py`; a path-safety helper (only inside `WORKSPACE_DIR`, resolving symlinks to their real path first, D16); `read_code()` with a max-lines limit.
- Done when: tests cover normal reads, `..` attacks, outside paths, **symlinks pointing outside the workspace**, missing files and the line limit.

**1.2 `run_security_scan`**
- Goal: security issues from bandit.
- Build: run bandit as a subprocess with JSON output and a timeout; parse into schemas.
- Done when: it finds the SQL-injection issue in the sample project; tests cover bandit errors and timeouts.

**1.3 `run_lint`**
- Goal: issues from ruff.
- Build: run ruff with JSON output and a timeout; parse into schemas.
- Done when: it returns the expected issues on the sample project; tests pass.

**1.4 `get_changed_functions`**
- Goal: map changed lines to functions.
- Build: `ast` walk returning function name, start line and end line for the given lines.
- Done when: tests cover nested functions, methods, lines outside any function and syntax errors.

**1.5 `find_callers`**
- Goal: find where a function is called.
- Build: `ast` scan of `.py` files in the repo (skip `.git`, venvs, `workspace` caches); return file and line.
- Done when: tests cover direct calls, method calls, no callers and files with syntax errors.

**1.6 `find_tests_for`**
- Goal: does a function have tests?
- Build: search test files (`tests/`, `test_*.py`, `*_test.py`) for references to the function name.
- Done when: it returns the right answer for the tested and untested functions in the sample project. **Ask me the Phase 1 interview questions.**

---

### PHASE 2: Code Analysis MCP Server (~2–3 days)

**2.1 Minimal server**
- Goal: the first working MCP server.
- Build: check the current MCP Python SDK docs; present the server API options and the stdio transport; after my approval, expose `read_code` only.
- Done when: `read_code` works in **MCP Inspector**.

**2.2 All 6 tools**
- Goal: expose every analyzer.
- Build: wrap the other 5 analyzers as thin tools with clear names, descriptions and input schemas.
- Done when: all 6 work in MCP Inspector on the sample project.

**2.3 Errors and limits**
- Goal: predictable behavior when things go wrong.
- Build: consistent error responses; max result counts; output size limits; timeouts.
- Done when: tests show clean errors for bad paths, missing files, tool timeouts and huge outputs.

**2.4 Server tests**
- Goal: automated tests through MCP itself.
- Build: tests that call the tools through an MCP client (in-process if the SDK supports it).
- Done when: all tool tests pass through the MCP layer.

**2.5 Connect to Claude Code**
- Goal: a real AI client uses my server.
- Build: register the server in Claude Code; write `docs/analysis_server.md` with setup steps and 3–4 example questions.
- Done when: Claude Code answers questions about the sample project using my tools. **Ask me the Phase 2 interview questions.**

---

### PHASE 3: GitHub Official Server and Demo Repo (~2 days)

**3.1 Tokens and server options**
- Goal: safe GitHub access.
- Build: explain the exact fine-grained permissions for both tokens (I create them); check the official server docs and present the options (local vs remote) with pros and cons. Ask me to choose.
- Done when: both tokens are in `.env` and the server choice is recorded in `PROGRESS.md`.

**3.2 Connect the official server**
- Goal: read GitHub data through MCP.
- Build: configure it in **read-only** mode with only the needed toolsets/tools; connect it to Claude Code.
- Done when: Claude Code can read a public PR's files and diff through it.

**3.3 Demo repo**
- Goal: a realistic target repo.
- Build: in a **separate folder**, a small Python app with a few tests and a GitHub Actions workflow running pytest. I push it to GitHub.
- Done when: the demo repo is on GitHub and its CI passes on main.

**3.4 First 3 planted-bug PRs**
- Goal: initial test cases.
- Build: 3 PRs: (1) a security bug, (2) missing error handling, (3) a new function without tests (with failing CI in one of them). Record the expected findings in `evals/labels.yaml`.
- Done when: the 3 PRs are open on GitHub; `labels.yaml` has file, line and category for each planted bug.

**3.5 Python MCP client**
- Goal: the reviewer can talk to both servers from code.
- Build: `reviewer/mcp_clients.py` (check the docs for the right client library and ask me); a small script that lists the tools of both servers and calls one tool on each.
- Done when: the script prints demo PR #1's changed files **and** bandit results from the sample project. **Ask me the Phase 3 interview questions.**

---

### PHASE 4: Reviewer Skeleton, no LLM (~2–3 days)

**4.1 State and Finding model**
- Goal: what the agent remembers.
- Build: `reviewer/state.py` with a **small** state (PR ref, PR info, changed files, changed lines, repo_dir, static findings, candidate findings, final findings, approval decision) and the shared Finding model (Section 4.4).
- Done when: the models validate; tests pass.

**4.2 Node: fetch_pr**
- Goal: get PR data.
- Build: call the GitHub server for PR info, files, diff and CI status; keep only `.py` files; parse the diff into changed line numbers (new-file side).
- Done when: tests with mocked MCP responses pass, including the diff-parsing edge cases.

**4.3 Node: checkout**
- Goal: the code at the PR commit, locally.
- Build: shallow clone at the head SHA into `WORKSPACE_DIR/<repo>-<sha>`, **without submodules** (D17); reuse it if it already exists; never log the token.
- Done when: it works on demo PR #1; tests cover reuse and failure, and confirm submodules are not cloned.

**4.4 Node: static_scan**
- Goal: findings from bandit and ruff.
- Build: call `run_security_scan` and `run_lint` via MCP; keep only issues on changed lines; convert them to Findings.
- Done when: demo PR #1's security bug is found; tests pass.

**4.5 Graph and CLI**
- Goal: the first end-to-end run.
- Build: `graph.py` wiring steps 1→2→3; `cli.py` with `python -m reviewer review <owner/repo> <pr>` printing the findings.
- Done when: the CLI prints the static findings for demo PR #1.

**4.6 Error handling**
- Goal: clear failures.
- Build: clear messages for: PR not found, repo not in `ALLOWED_REPOS`, no Python files changed, MCP server not reachable.
- Done when: tests cover every case. **Ask me the Phase 4 interview questions.**

---

### PHASE 5: Investigate and Validate, with LLM (~4–5 days)

**5.1 Swappable LLM**
- Goal: change the model with one `.env` line.
- Build: `reviewer/llm.py` factory for `groq` and `gemini` (check that the chosen models support tool calling); a dev cache controlled by `LLM_CACHE`; an LLM call counter.
- Done when: switching `LLM_PROVIDER` works; mocked tests pass; the cache works.

**5.2 Investigate prompt**
- Goal: a clear, safe system prompt.
- Build: in `prompts.py`: role, the 4 categories, "evidence required", the untrusted-content rule (D14) and the output format. **Show me the prompt before using it.**
- Done when: I approve the prompt.

**5.3 Node: investigate**
- Goal: the agent finds problems.
- Build: a tool-calling loop using the Code Analysis tools (plus GitHub tools only if needed), capped by `MAX_AGENT_ROUNDS`, returning structured candidate findings.
- Done when: it runs on the 3 demo PRs and returns candidate findings with evidence.

**5.4 Validate: code checks**
- Goal: remove obviously wrong findings without an LLM.
- Build: checks that the file exists, the line is in the diff, the evidence matches the line (±2 lines); remove duplicates (including against static findings).
- Done when: tests show fake or wrong-line findings get removed.

**5.5 Validate: LLM check**
- Goal: remove weak findings.
- Build: **one batched** LLM call that judges all remaining findings; drop rejected ones and record the reason.
- Done when: it works on the 3 demo PRs; the dropped findings and reasons are visible in debug output.

**5.6 Wire into graph and CLI**
- Goal: the full analysis pipeline.
- Build: add steps 4–5 to the graph; the CLI groups findings by severity and shows the LLM call count and total time.
- Done when: the full run works on all 3 demo PRs with **both** Groq and Gemini. **Ask me the Phase 5 interview questions.**

---

### PHASE 6: Human Approval and Publish (~2 days)

**6.1 Approval node**
- Goal: pause for my decision.
- Build: a LangGraph interrupt plus a checkpointer; the CLI asks `y / n / e`.
- Done when: `n` ends with nothing published and `y` continues to publish (dry-run).

**6.2 Edit option**
- Goal: let me fix findings before posting.
- Build: with `e`, I can remove findings by number and edit a message; then I'm asked again.
- Done when: the edited findings are the ones passed to publish.

**6.3 Publisher (dry-run)**
- Goal: format the review.
- Build: `publisher.py` formats a summary plus inline comments; with `PUBLISH_DRY_RUN=true` it only prints.
- Done when: the dry-run output looks right for demo PR #1.

**6.4 Publisher (real)**
- Goal: post to GitHub.
- Build: post one PR review via the GitHub REST API using `GITHUB_WRITE_TOKEN`; inline comments only on diff lines, others in the summary; handle API errors.
- Done when: the review appears on demo PR #1; mocked HTTP tests pass.

**6.5 Safety tests**
- Goal: prove publishing is safe.
- Build: tests proving: no publish without `y`; no publish to repos outside `ALLOWED_REPOS`; dry-run never calls the API.
- Done when: all safety tests pass. **Ask me the Phase 6 interview questions.**

---

### PHASE 7: Evaluation (~3 days)

**7.1 Full dataset**
- Goal: enough test cases.
- Build: expand the demo repo to **12–15 planted-bug PRs** covering all 4 categories, plus **2 clean PRs** (no bugs) to measure false positives; update `labels.yaml`.
- Done when: all PRs are on GitHub and labeled.

**7.2 Eval runner**
- Goal: run the reviewer on all PRs automatically.
- Build: `evals/run_eval.py` runs the graph **without approval and publish** on every labeled PR and saves the raw results as JSON.
- Done when: one full run completes and its results are saved.

**7.3 Metrics**
- Goal: turn the results into numbers.
- Build: matching rule (same file, line ±3, same category); recall and precision overall and per category; average LLM calls and time per PR.
- Done when: the matching logic has unit tests and the metrics print correctly.

**7.4 Compare models**
- Goal: Groq vs Gemini.
- Build: run the eval with both providers; produce a markdown results table.
- Done when: the table is in `evals/RESULTS.md`.

**7.5 Error analysis**
- Goal: understand the misses and false positives.
- Build: review every miss and false positive; write 5–6 short lessons in `RESULTS.md`. **Do not change prompts or code here.** If you see an improvement, propose it and ask me.
- Done when: `RESULTS.md` is complete. **Ask me the Phase 7 interview questions.**

---

### PHASE 8: Documentation and Demo (~2 days)

**8.1 Architecture diagram**
- Goal: a clear diagram.
- Build: a Mermaid diagram of Section 4.1 plus the LangGraph flow, for the README.
- Done when: it renders on GitHub.

**8.2 README**
- Goal: a professional README.
- Build: what and why, architecture, key design decisions (Section 3), setup, usage, security model, eval results, limitations, Future Work (Section 10).
- Done when: I approve it.

**8.3 Fresh setup test**
- Goal: anyone can run it.
- Build: follow the README exactly from a fresh clone; fix any missing steps; run `pip-audit` again.
- Done when: a fresh clone works by following only the README, and `pip-audit` is clean (or the findings are reported to me).

**8.4 Example interactions**
- Goal: show the project in action.
- Build: `docs/examples.md` with Claude Code questions using my server, plus one full reviewer run output.
- Done when: the examples are real outputs, not made up.

**8.5 Demo script and resume bullets**
- Goal: ready for interviews.
- Build: a 2-minute demo video script (I record it) and 3 resume bullets using the real eval numbers.
- Done when: I approve both. **Ask me the final interview questions on the whole project.**

---

### PHASE 9: GitHub Action deployment

Scope: **only** the GitHub Action (no Docker, no web UI, no new reviewer features). Public repos only. The frozen
prompts and the reviewer's logic do not change, so the eval results stay valid. Trigger: `pull_request` (never
`pull_request_target`); PRs from forks are skipped. The PR's code is never run on the runner; no LLM cache in CI.

**9.1 Non-interactive mode**
- Goal: run the review without the terminal prompt, and post a saved review later.
- Build: `python -m reviewer prepare <owner/repo> <pr> --out DIR` runs the unchanged graph; at the approval pause it
  saves `review.json` (repo, PR number, head SHA, the review from `build_review()`) and `summary.md` (exactly the
  escaped markdown that would be posted), then answers "rejected". `python -m reviewer post <review.json>` checks
  the file, `ALLOWED_REPOS` and `PUBLISH_DRY_RUN` (still true by default) and calls the existing `post_review()`.
  The `review` command is unchanged.
- Done when: all tests pass, including the prompt-freeze test; `prepare` on demo PR #1 writes both files; `post` in
  a dry run prints that review with no HTTP call (tested); the posted body equals what `summary.md` shows (tested).

**9.2 Reusable workflow, tested on demo-repo**
- Goal: the reviewer runs on GitHub's runner on every PR, and posts only after a person approves.
- Build: `.github/workflows/review.yml` (`workflow_call`, secret `GROQ_API_KEY`). Job `prepare` (GITHUB_TOKEN
  read-only): Code-Reviewer's own code, `uv sync --frozen`, GitHub's MCP server binary pinned and sha256-checked,
  `prepare` with `ALLOWED_REPOS` = the current repo, `PUBLISH_DRY_RUN=true`, `LLM_CACHE=false`; the review as an
  artifact (retention 7 days) and in the job summary. Job `publish`: environment `code-review` (required
  reviewer), only `pull-requests: write`, runs `post` on the artifact. Actions pinned by commit SHA; a concurrency
  group per PR; both jobs skip fork PRs. Check GitHub's docs for the called workflow's own SHA; if none, a
  `reviewer-ref` input. `tests/test_workflow.py` checks these rules in the YAML. In demo-repo: a caller workflow
  and a new test PR (not #1-15, `labels.yaml` unchanged).
- Done when: on the test PR, `prepare` passes and shows the review in the job summary; `publish` waits for
  approval; a rejection posts nothing; an approval posts exactly one COMMENT review equal to the artifact; the job
  logs show the planned token permissions.

**9.3 v1 release and README**
- Goal: any team can use it with a small workflow file.
- Build: the `v1` tag (I push it); demo-repo's caller switched to `@v1`; a README section "Use it in your repo"
  (caller file, secret, environment, pinning a commit SHA instead of `@v1`, fork PRs, `ALLOWED_REPOS` and the dry
  run in the Action, privacy, Groq's free-tier limits, and that job summaries and artifacts in a public repo are
  visible to everyone, even for rejected reviews); Sections 2 and 10 of this file updated.
- Done when: a run with `@v1` works on demo-repo; I approve the README section; all tests pass.

---

## 10. Future Work (README only; do not build)

- Web UI (FastAPI backend + simple frontend) to view and approve reviews
- A GitHub App instead of the Action (its own identity and permissions, also for private repos)
- Docker image
- Baseline comparison: single LLM call vs agent
- Monitoring the reviewer with my spanIQ observability framework
- Support for more languages
- Security for a deployed version: login/authentication and HTTPS for the UI, webhook signature verification, a GitHub App instead of personal tokens, a secrets manager, a sandboxed container (no network) for analysis, per-user rate limits and spending caps, audit logs of approvals and publishes

---

## 11. Sub-phase Prompt Template (what I will send you)

```
We are starting Sub-phase X.Y: <name>.
Follow Section 0 (Working Rules) and the Sub-phase X.Y section of PROJECT_SPEC.md.
First read PROGRESS.md, then give me your plan and wait for my approval.
Work only on Sub-phase X.Y and stop when its "Done when" is complete.
```