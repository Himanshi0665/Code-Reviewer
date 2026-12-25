# Code Reviewer

An agentic code reviewer for Python pull requests on GitHub. A LangGraph agent reads the pull request through
GitHub's official MCP server, analyzes a local checkout through its own Code Analysis MCP server, and reports
findings that each come with evidence from the code. **Nothing is posted until a human approves it.**

**Built with:** Python, MCP (Python SDK), LangGraph, Pydantic, httpx, bandit, ruff, Python `ast`, pytest, and Groq or
Gemini as the LLM.

On the 10 planted bugs of the held-out evaluation PRs, the reviewer with `openai/gpt-oss-120b` found **7 of 10
(70%)**, **7 of 9 (78%)** of its findings were correct, and it raised **no false alarm on the 2 clean PRs**. See
[Evaluation results](#evaluation-results) for the details and the caveats.

**A real review it posted:** [demo-repo PR #1](https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-6476470904)
(after approval, as a COMMENT review with an inline comment on the changed line).

![The reviewer's comment on demo-repo PR #1: a SQL injection found by bandit B608, with the evidence line](docs/images/review-pr1.png)

## Why

LLM code reviewers are easy to build and hard to trust: they invent problems, repeat what a linter already said,
and act on whatever text a pull request contains. This project tries the opposite approach:

- **Deterministic steps first.** Fetching the PR, checking it out and running bandit and ruff use no LLM. The LLM
  is used only where reasoning is needed: investigating the change, and judging its own findings.
- **Evidence or nothing.** Every finding names a file, a changed line and the code it is about. Code checks drop
  findings whose evidence does not match the file, that are not on a changed line, or that repeat a static finding.
- **A human decides.** The review is shown first; you approve, reject or edit it. Publishing is a separate step with
  its own token, off by default.
- **Read-only tools.** Both MCP servers can only read. The reviewed code is never run.

## Architecture

The reviewer is started from the command line, reads GitHub through the official MCP server (read-only, one tool),
analyzes a shallow checkout through its own MCP server, and asks an LLM to investigate. Details and a step table:
[docs/architecture.md](docs/architecture.md).

```mermaid
flowchart LR
    you(["You"])
    subgraph machine["Your machine"]
        reviewer["Code Reviewer<br/>CLI + LangGraph agent"]
        ghmcp["GitHub official MCP server<br/>pinned binary, stdio<br/>read-only mode, pull_request_read only"]
        analysis["Code Analysis MCP server<br/>stdio, read-only, 6 tools<br/>bandit, ruff, Python ast"]
        workspace[("WORKSPACE_DIR<br/>shallow checkout of the PR head")]
        cache[(".llm_cache")]
        publisher["Publisher"]
    end
    github["GitHub<br/>API and git"]
    llm["LLM provider<br/>Groq or Gemini<br/>OpenAI-compatible API"]

    you -->|"python -m reviewer review owner/repo N"| reviewer
    reviewer -->|"MCP: PR info, diff, CI status"| ghmcp
    ghmcp -->|"read token"| github
    github -->|"shallow git clone<br/>no token, no submodules"| workspace
    reviewer -->|"MCP: scans and code reading"| analysis
    analysis -->|"reads only inside, never runs the code"| workspace
    reviewer -->|"HTTPS: prompts include the reviewed code"| llm
    reviewer ---|"replies cached locally"| cache
    reviewer -->|"only after you answer y"| publisher
    publisher -->|"REST, write token: one COMMENT review<br/>only for ALLOWED_REPOS, never in a dry run"| github
```

The review is a LangGraph graph. Yellow nodes call the LLM; the blue node pauses until you answer.

<!-- langgraph-flow: tests/test_architecture_md.py checks these node names against reviewer/graph.py -->
```mermaid
flowchart TD
    START(["Start: owner/repo and PR number"])
    fetch_pr["1. fetch_pr<br/>PR info, changed lines, CI status<br/>(GitHub MCP server)"]
    checkout["2. checkout<br/>shallow clone at the head commit"]
    static_scan["3. static_scan<br/>bandit + ruff, changed lines only"]
    investigate["4. investigate<br/>LLM agent loop, at most MAX_AGENT_ROUNDS rounds<br/>read_code, find_callers, find_tests_for, report_findings"]
    validate["5. validate<br/>code checks, then one LLM judge call"]
    human_approval{{"6. human_approval<br/>pause: y / n / e"}}
    publish["7. publish<br/>dry run: print the review<br/>real: post one COMMENT review"]
    STOP(["End"])

    START --> fetch_pr
    fetch_pr -->|"Python files changed"| checkout
    fetch_pr -->|"no Python files"| STOP
    checkout --> static_scan
    static_scan --> investigate
    investigate --> validate
    validate -->|"findings left"| human_approval
    validate -->|"no findings"| STOP
    human_approval -->|"y: approve"| publish
    human_approval -->|"n: reject"| STOP
    human_approval -->|"e: edit, show again"| human_approval
    human_approval -->|"e removed every finding"| STOP
    publish --> STOP

    classDef llm fill:#fff3cd,stroke:#b8860b,color:#000
    classDef pause fill:#dbeafe,stroke:#1f6feb,color:#000
    class investigate,validate llm
    class human_approval pause
```

## Key design decisions

**Architecture**

- **GitHub's official MCP server, read-only, one tool** (`pull_request_read`), as a pinned, checksum-verified binary.
  Rebuilding it would add nothing; fewer tools mean better tool choice.
- **An own Code Analysis MCP server** with 6 tools: `read_code`, `run_security_scan` (bandit), `run_lint` (ruff),
  `get_changed_functions`, `find_callers` and `find_tests_for` (Python `ast`). It knows nothing about GitHub and
  only reads a folder inside `WORKSPACE_DIR`, so it can be tested on any folder and used from Claude Code too.
- **A LangGraph graph with 7 steps**, the first three without an LLM: cheap, fast and predictable.
- **A CLI and a GitHub Action, Python files only:** no web UI, because the agent is the interesting part, and Python
  keeps the `ast` tools simple. The Action is a reusable workflow that posts only after approval
  ([Use it in your repo](#use-it-in-your-repo)).

**The LLM**

- **Swappable provider:** Groq or Gemini, chosen in `.env`, both through their OpenAI-compatible APIs.
  **`openai/gpt-oss-120b` on Groq is the default:** in the [model comparison](evals/RESULTS.md#results), Groq
  rejected gpt-oss-20b's tool calls on 9 of 12 held-out PRs with the same prompts. Gemini was planned as the second model
  but its free tier was overloaded on every try.
- **At most `MAX_AGENT_ROUNDS` (default 8) investigate rounds**, and **one batched judge call** for all findings:
  fewer requests on free tiers.
- **An LLM response cache** for development (`LLM_CACHE`), keyed on the provider, model and the whole request.

**Safety**

- **Publishing is outside MCP,** with a separate write token, only after explicit approval, only to repos in
  `ALLOWED_REPOS`, and as a dry run by default.
- **PR content is untrusted data.** The LLM is told never to follow instructions found in it; the approval step is
  the last defense.
- **The reviewed code is never run** (static analysis only), is cloned **without submodules**, and every path is
  checked against `WORKSPACE_DIR` **after resolving symlinks**.
- **Only your own or public repositories:** the reviewed code is sent to the LLM provider.

## Setup

**Prerequisites**

- Python 3.12, [uv](https://docs.astral.sh/uv/) and git.
- **GitHub's official MCP server v2.4.1**, downloaded and checked against its sha256:
  [docs/github_server.md](docs/github_server.md).
- **A read token:** a fine-grained GitHub token with **Repository access: Public repositories** (read-only, no extra
  permissions).
- **A write token** (only for real publishing): a fine-grained token with **Only select repositories: your demo
  repo** and **Pull requests: Read and write**. Without that permission, posting fails with HTTP 403.
- **An LLM key:** Groq (`GROQ_API_KEY`) or Gemini (`GEMINI_API_KEY`). Both have free tiers.

**Install**

```
git clone https://github.com/Himanshi0665/Code-Reviewer.git
cd Code-Reviewer
uv sync
cp .env.example .env
```

Fill in `.env` (it is git-ignored; secrets live only there): `GITHUB_READ_TOKEN`, `GITHUB_MCP_SERVER_PATH` (the
absolute path of the server binary), `ALLOWED_REPOS` (e.g. `your-username/demo-repo`) and the key for
`LLM_PROVIDER`. Leave `PUBLISH_DRY_RUN=true`. Then check the install:

```
uv run pytest -q
```

## Usage

```
uv run python -m reviewer review owner/repo 7            # review PR #7 (owner/repo must be in ALLOWED_REPOS)
uv run python -m reviewer review owner/repo 7 --debug    # also show the dropped findings and why
```

The findings are printed by severity, then the reviewer asks `Publish this review? [y/n/e]`: `y` approves, `n`
rejects, `e` lets you remove findings or rewrite their messages first. With `PUBLISH_DRY_RUN=true` (the default)
an approved review is only printed. To really post it, set `GITHUB_WRITE_TOKEN` in `.env` and turn the dry run off
for one command; the prompt then reads `Post this review to GitHub? [y/n/e]`:

```
# bash (Linux, macOS, Git Bash)
PUBLISH_DRY_RUN=false uv run python -m reviewer review owner/repo 7

# Windows PowerShell
$env:PUBLISH_DRY_RUN="false"; uv run python -m reviewer review owner/repo 7; Remove-Item Env:PUBLISH_DRY_RUN
```

- Another provider or model for one run (environment variables override `.env`):

  ```
  # bash
  LLM_PROVIDER=gemini uv run python -m reviewer review owner/repo 7
  LLM_MODEL=openai/gpt-oss-20b uv run python -m reviewer review owner/repo 7

  # Windows PowerShell
  $env:LLM_PROVIDER="gemini"; uv run python -m reviewer review owner/repo 7; Remove-Item Env:LLM_PROVIDER
  ```
- Lines on stderr that start with `time=... level=INFO` are the GitHub MCP server's own log messages. They are
  harmless; the review itself is printed on stdout.
- The Code Analysis server also works on its own from Claude Code: [docs/analysis_server.md](docs/analysis_server.md).
- Real example runs (Claude Code with the Code Analysis server, a full review of demo PR #7, a refused repository):
  [docs/examples.md](docs/examples.md).
- The evaluation: `uv run python -m evals.run_eval` (runs the graph on every labeled PR, never publishes),
  `uv run python -m evals.metrics <results file>` and `uv run python -m evals.compare <file> <file>`.

## Use it in your repo

The reviewer also runs as a GitHub Action on every pull request, on GitHub's runner. It prepares the review, then
waits: **nothing is posted until a person you chose approves it.** You need a **public repository** (the approval
step uses an environment with required reviewers, and only public repositories are supported) and a Groq API key.
Only the PR's Python files are reviewed.

**Live example:** [the review it posted on demo-repo PR #16](https://github.com/Himanshi0665/demo-repo/pull/16#pullrequestreview-6507438171),
after an approval in the Action.

**1. Create the `code-review` environment first.** Settings → Environments → New environment, named `code-review`:

- **Required reviewers:** add the people who may approve a review.
- **Prevent self-review:** leave it off if you review your own PRs alone; turn it on in a team, so the person who
  pushed cannot approve the review of their own change.
- **Untick "Allow administrators to bypass".** Otherwise a repository admin can post without the approval step. This
  setting is only in the GitHub UI; the REST API has no field for it.
- **Deployment branches and tags:** No restriction (a PR run's ref is `refs/pull/<n>/merge`, which a branch rule
  would not match).

Do this before adding the workflow file. If the environment is missing, GitHub creates it on the first run with no
rules; the publish job then sees that no reviewer is required and stops before posting.

**2. Add the Groq key.** Settings → Secrets and variables → Actions → New repository secret: `GROQ_API_KEY`.

**3. Add the workflow file** `.github/workflows/code-review.yml`:

```yaml
name: Code review

on:
  pull_request:   # never pull_request_target

permissions: {}

jobs:
  review:
    permissions:
      actions: read         # the publish job checks that code-review requires a reviewer
      checks: read          # the PR's CI status, part of what the reviewer reads
      contents: read
      pull-requests: write  # used only by the publish job, after approval
    uses: Himanshi0665/Code-Reviewer/.github/workflows/review.yml@v1
    secrets:
      GROQ_API_KEY: ${{ secrets.GROQ_API_KEY }}
```

A called workflow can only lower these permissions, never raise them: the prepare job gets only `contents`,
`pull-requests` and `checks` read; the publish job gets `actions: read` and `pull-requests: write`. The setting
"Allow GitHub Actions to create and approve pull requests" can stay off: the review is a COMMENT, never an approval.

**What happens on each PR:**

1. **Prepare** (read-only token): the reviewer fetches the PR, analyzes it and shows the proposed review in the
   run's **job summary**, exactly as it would be posted. Nothing is posted.
2. **Publish** waits for approval: open the run, then **Review deployments** → `code-review`.
   - **Approve and deploy:** the saved review is posted as one COMMENT review, unchanged.
   - **Reject:** nothing is posted, and GitHub marks the run as failed.
3. A new push to the PR cancels the older run, also while it waits for approval, and a new review starts.

**Which version to use:**

| `uses: ...review.yml@` | What you get |
|---|---|
| `@v1` | The current release, and later backward-compatible fixes: the `v1` tag is moved to them. |
| `@v1.0.0` | Exactly this release. This tag is never moved. |
| `@<full commit SHA>` | The strictest choice: a tag can be moved by the repository owner, a commit cannot change. |

The reviewer's code that runs is always the commit of the workflow file you pinned, so pinning the workflow also
pins the code. GitHub's MCP server is a pinned version whose sha256 is checked, and every action the workflow uses
is pinned by commit SHA.

**Good to know:**

- **Nothing to review:** when a PR changes no Python files, or the reviewer finds nothing, prepare is green, the
  job summary says "No Python files changed in this PR: nothing to review." or "No findings: nothing to post.",
  and publish is skipped.
- **Skipped PRs:** PRs from forks (GitHub gives them no secrets and a read-only token) and PRs opened by Dependabot
  (they get only Dependabot secrets, even when a person re-runs them).
- **The same gates as the CLI:** `ALLOWED_REPOS` is set to your repository only; the prepare job runs with the dry
  run on and cannot post; the PR's code is never run, only analyzed; the LLM cache is off.
- **Everything the review shows is public.** In a public repository, job summaries and artifacts can be seen by
  anyone, **also for rejected reviews**. The artifact (the saved review) is deleted after 7 days; the job summary
  stays with the run.
- **If a run fails:** a red prepare job is most often Groq's rate limit (HTTP 429) or a tool call Groq rejected
  (HTTP 400); the error is in the log of the step "Review the pull request", and re-running the job usually
  helps. In a red publish job, a 403 means the caller is missing `actions: read` or `pull-requests: write`, and
  "has no required reviewers" means `code-review` needs a reviewer; nothing was posted in either case.
- **Privacy:** the PR's changed code and its text are sent to Groq. Use it only on code you may share.
- **Cost of one run:** about 3 Groq calls and about 3,500 tokens with `openai/gpt-oss-120b` (measured in three runs
  on demo-repo). Every push starts a new run, and a cancelled run may already have used its calls. Groq's free-tier
  limits apply **per organization**, so all repositories using the same Groq account share them: see
  [Groq's rate limits](https://console.groq.com/docs/rate-limits).

## Security model

- **Two tokens with different jobs.** The read token (public repositories, read-only) is used only by GitHub's MCP
  server, which runs in read-only mode with one tool. The write token (one repository, pull requests only) is used
  only by the publisher.
- **Four gates before anything is posted:** your `y`, the dry run turned off, the repository in `ALLOWED_REPOS`
  (checked again right before posting), and the write token. The result is one COMMENT review; the reviewer never
  approves or requests changes.
- **The reviewed code is data, never a program.** It is cloned without a token or submodules into `WORKSPACE_DIR`,
  read only through path checks that resolve symlinks, and analyzed statically. Its tests and scripts are never
  run.
- **Prompt injection.** PR text is marked as untrusted, and the LLM is told not to follow instructions in it. Text
  posted to GitHub is escaped so it cannot mention users, create links or show images (checked on the rendered
  review on GitHub).
- **Secrets only in `.env`.** They are never logged, printed, committed or written to the LLM cache, and error
  messages from GitHub are redacted before they are shown.
- **Privacy.** The reviewed code is sent to the LLM provider, so only your own or public repositories should be
  reviewed.

## Evaluation results

15 labeled PRs on a [demo repository](https://github.com/Himanshi0665/demo-repo): **12 held-out PRs** (10 with one
planted bug each, across 4 categories, and 2 clean PRs), created **after the prompts were frozen**, plus 3 PRs used
while writing the prompts, reported separately. A finding counts when it names the same file, a line within 3 of
the bug, and the same category. A PR whose review failed counts as **missed**. Full method, tables and error
analysis: [evals/RESULTS.md](evals/RESULTS.md).

| Held-out PRs, after the judge | gpt-oss-120b | gpt-oss-20b |
|---|---|---|
| Recall (planted bugs found) | 7 of 10 (70%) | 1 of 10 (10%) |
| Precision (findings that were right) | 7 of 9 (78%) | 1 of 1 (100%) |
| Clean PRs with no false positives | 2 of 2 (100%) | 2 of 2 (100%) |
| Not reviewed (the review stopped on an error) | 2 of 12 (17%) | 9 of 12 (75%) |

With gpt-oss-120b, the judge raised precision from 8 of 15 (53%) to 7 of 9 (78%) and lowered recall from 8 of 10
(80%) to 7 of 10 (70%): it removed 5 false findings and one real bug. gpt-oss-20b's precision rests on a single
finding.

**Lessons** (details and counts in [RESULTS.md](evals/RESULTS.md#lessons)):

1. Rejected tool calls cost more than wrong judgments: the provider rejected a tool call in 13 of 30 reviews.
2. The judge buys precision with recall, and fails when the proof is in another file.
3. A category name means what the model thinks it means (`missing_test` read as "this case is not tested").
4. Both remaining false positives sit on the planted bug's own line, with another category.
5. The model matters more than the prompt for tool use.
6. Free-tier rate limits shape how an evaluation runs.

## Limitations

- **A small evaluation.** 10 planted bugs: one finding moves recall by 10 points.
- **The bugs were planted by an AI that knows the reviewer's design,** which may make them easier or harder than real
  bugs.
- **The judge is the same model as the finder,** so it may approve its own mistakes.
- **One run per model,** and the prompts were tuned with gpt-oss-120b, so gpt-oss-20b ran on prompts not tuned for it.
- **A rejected tool call stops the review.** Groq validates tool calls itself and answers HTTP 400; the reviewer does
  not recover yet (13 of 30 evaluation reviews).
- **Changes that only delete lines are invisible:** findings and inline comments need a line on the new side.
- **`find_callers` and `find_tests_for` match by name,** without type information.
- **Python only, a CLI and a GitHub Action only (no web UI), free tiers:** Groq allows about 100 requests a day per
  model, Gemini 20; Gemini's OpenAI-compatible API is in beta. The Action supports public repositories only and
  uses Groq only.

## Future Work

**Rule: the ideas from the evaluation come from the held-out results, so any version that implements them must be
evaluated on new held-out PRs, not on #4-#15.**

From the error analysis, first priorities:

- **Recover from tool calls the provider rejects** (the biggest loss): answer the error and allow one more round.
- **Map bandit rules to categories,** e.g. B110 and B112 as `error_handling`.
- **A deterministic `missing_test` check:** drop the finding when `find_tests_for` says the function has tests.

Later: a judge that can see the functions a claim depends on; a judge from another model; repeated runs to measure
variance; Gemini as a third column when its free tier is available.

Beyond this project: a web UI (FastAPI backend and a simple frontend) to view and approve reviews; a GitHub App
instead of the Action (its own identity and permissions, also for private repositories); a Docker image; a baseline comparison (one LLM call vs the agent); monitoring with my
spanIQ observability framework; more languages; and, for a deployed version, login and HTTPS, webhook signature
checks, a GitHub App instead of personal tokens, a secrets manager, a sandboxed container without network for the
analysis, per-user rate limits and spending caps, and audit logs of approvals and publishes.

## Project layout

| Folder | What is in it |
|---|---|
| `reviewer/` | The LangGraph agent: graph, nodes, LLM client, publisher, CLI |
| `analysis_server/` | The Code Analysis MCP server: tool definitions and the analyzers |
| `evals/` | Labels, the evaluation runner, metrics, the model comparison and [RESULTS.md](evals/RESULTS.md) |
| `.github/workflows/` | `review.yml`, the reusable GitHub Action ([Use it in your repo](#use-it-in-your-repo)) |
| `docs/` | Architecture, setting up the two MCP servers |
| `tests/` | Over 1,000 tests (`uv run pytest`); ruff and bandit run clean |

## How it was built

Built with AI-assisted development (Claude Code). The design decisions, code reviews and evaluation choices were
made and checked by me, Himanshi.

## License

[MIT](LICENSE)
