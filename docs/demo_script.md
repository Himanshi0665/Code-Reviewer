# Demo script (2 minutes)

A script for a 2-minute screen recording: what to show, what to type, and what to say. The review command was
rehearsed in a real terminal (see [Rehearsal](#rehearsal)); the Claude Code question is the one run for
[examples.md](examples.md#question-4-a-path-outside-the-workspace). The figures come from
[evals/RESULTS.md](../evals/RESULTS.md) (held-out PRs only), and `tests/test_readme_numbers.py` checks them.

## Before recording

- **Use Git Bash, not PowerShell**, opened in the repository folder. The commands were rehearsed in Git Bash.
- `.env` has `PUBLISH_DRY_RUN=true`, so nothing can be posted.
- **The LLM cache is in place** (`.llm_cache/`, written by the evaluation run). Then the review of PR #7 makes 0 LLM
  calls and takes about 10 s. Without the cache it makes 4 fresh Groq requests.
- Clear Python's bytecode cache once: `find . -name __pycache__ -type d -not -path './.venv/*' -prune -exec rm -rf {} +`
- Open three things: this repository's README on GitHub (scrolled to the first diagram), the
  [posted review on demo PR #1](https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-6476470904), and
  VS Code with a Claude Code chat in this repository (`claude mcp list` shows `code-analysis: ... ✔ Connected`).
- Make the terminal font large enough to read in the video.
- Do one full practice run by hand: type `n` yourself at the prompt.

## Script

| Time | On screen | Say |
|---|---|---|
| 0:00-0:15 | The README's first lines on GitHub | "LLM code reviewers are easy to build and hard to trust: they invent problems and act on whatever a pull request says. This one has to show evidence for every finding, and nothing is posted until a human approves it." |
| 0:15-0:35 | The README's architecture diagram | "A LangGraph agent reads the pull request through GitHub's official MCP server, read-only, and analyzes a local checkout through my own MCP server with six tools: bandit, ruff, and four Python `ast` tools. The first three steps use no LLM at all." |
| 0:35-1:15 | Git Bash: run the review below, wait for the prompt, type `n` | (while it runs) "This is demo PR #7, one of the held-out test PRs. The static scan finds nothing on the changed lines. Then the agent investigates: it reads the code, checks for tests, and reports two candidates. A second LLM pass, the judge, drops one, because the function already has tests. What is left is the planted bug: `convert_to_base` multiplies by the rate instead of dividing." (at the prompt) "Nothing is posted until I approve. This is a dry run, and I answer no." (if asked about the `time=` lines) "Those are GitHub's MCP server's own log lines." |
| 1:15-1:30 | The browser: the posted review on demo PR #1 | "This is a real review it posted after I approved it: a SQL injection found by bandit, as an inline comment on the changed line." |
| 1:30-1:45 | VS Code, Claude Code chat: ask the question below, answer **Yes** at the permission prompt | "My analysis server also works on its own in Claude Code. If I ask it to read a file outside the workspace, the server refuses." |
| 1:45-2:00 | `evals/RESULTS.md` on GitHub, the held-out table | "I froze and tagged the prompts before creating the 12 held-out PRs. With gpt-oss-120b it found 7 of 10 (70%) planted bugs, 7 of 9 (78%) of its findings were right, and it raised no false alarm on 2 of 2 (100%) clean PRs. 2 of 12 (17%) PRs were not reviewed, because the provider rejected a malformed tool call: that is the first thing I would fix." |

The review (0:35):

```
uv run python -m reviewer review Himanshi0665/demo-repo 7 --debug
```

The Claude Code question (1:30): *"Try to read ../../conftest.py from sample_project."* Answer **Yes** (this call
only), not "Yes, and don't ask again", so the tool stays out of the allow list.

What the review prints is in [examples.md](examples.md#2-a-full-reviewer-run-on-demo-pr-7) (stdout and our log
lines), and the Claude Code answer in [examples.md](examples.md#question-4-a-path-outside-the-workspace).

## Rehearsal

On 2026-12-23 the review command ran in a real Windows console (ConPTY) through Git Bash, with `n` and Enter sent
as keystrokes by a script only after the prompt appeared on the screen: the prompt `Publish this review? [y/n/e]` showed after 9.2 s, the run printed
"Rejected: nothing was published." and ended with exit code 0 after 11.5 s, with 0 LLM calls (4 from the cache).

**Do not filter stderr in the recording** (for example `2> >(grep -v '^time=' >&2)` to hide GitHub's `time=`
lines). In a real terminal Python writes the `input()` prompt to stderr, and a line filter holds a line without a
newline back. The rehearsal with that filter showed the report, then nothing for 45 s, without the prompt: it looks
frozen. (With piped input, as in [examples.md](examples.md), the prompt goes to stdout, so the problem does not show
there.)
