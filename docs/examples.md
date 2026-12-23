# Examples

Real outputs from 2026-12-23, copied from the runs by a script, not written by hand. Nothing here was edited
except where a section says so (one stated filter on stderr).

1. [Claude Code using the Code Analysis MCP server](#1-claude-code-using-the-code-analysis-mcp-server): four
   questions.
2. [A full reviewer run on demo PR #7](#2-a-full-reviewer-run-on-demo-pr-7).
3. [A refused repository](#3-a-refused-repository): the `ALLOWED_REPOS` gate.

`tests/test_examples_md.py` keeps this page honest: it re-runs every Code Analysis tool call below and checks
that the result is exactly the one shown, and it checks the PR #7 findings against the committed evaluation
results (`evals/results/groq-20261223T103706Z.json`).

## 1. Claude Code using the Code Analysis MCP server

The server registered as in [analysis_server.md](analysis_server.md), with `WORKSPACE_DIR` set to
`tests/fixtures` (which holds `sample_project`). Each question ran as one non-interactive Claude Code session
(Claude Code 2.1.353), allowing the server's tools for that command only:

```
claude -p "<question> Use only the code-analysis tools." --output-format stream-json --verbose \
  --allowedTools "mcp__code-analysis__*"
```

Each example shows the server's tool calls with their arguments and the exact result Claude Code received
(compact JSON, or the error text), then Claude's answer. Before its first call, Claude Code also ran its
built-in `ToolSearch` once to load the tools' schemas; that is not a call to the server, so it is left out.

### Question 1: security scan, lint and tests

*"In repo_dir sample_project, run a security scan and lint on db.py and client.py, and tell me whether find_user has tests."*

```text
call mcp__code-analysis__run_security_scan {"repo_dir": "sample_project", "files": ["db.py", "client.py"]}
result {"issues":[{"file":"client.py","line":10,"test_id":"B113","test_name":"request_without_timeout","severity":"medium","confidence":"low","cwe_id":400,"message":"Call to requests without timeout","code":"9     \"\"\"Return the price from the price service.\"\"\"\n10     response = requests.get(url)\n11     try:\n"},{"file":"db.py","line":8,"test_id":"B608","test_name":"hardcoded_sql_expressions","severity":"medium","confidence":"low","cwe_id":89,"message":"Possible SQL injection vector through string-based query construction.","code":"7     \"\"\"Return the user row with this name, or None.\"\"\"\n8     query = f\"SELECT id, name, email FROM users WHERE name = '{name}'\"\n9     return conn.execute(query).fetchone()\n"}],"errors":[],"truncated":false}
call mcp__code-analysis__run_lint {"repo_dir": "sample_project", "files": ["db.py", "client.py"]}
result {"issues":[{"file":"client.py","line":3,"column":8,"end_line":3,"code":"F401","name":"unused-import","message":"`os` imported but unused","url":"https://docs.astral.sh/ruff/rules/unused-import"},{"file":"client.py","line":13,"column":5,"end_line":13,"code":"E722","name":"bare-except","message":"Do not use bare `except`","url":"https://docs.astral.sh/ruff/rules/bare-except"}],"errors":[],"truncated":false}
call mcp__code-analysis__find_tests_for {"repo_dir": "sample_project", "function_name": "find_user"}
result {"function_name":"find_user","has_tests":false,"references":[],"test_files_scanned":1,"errors":[],"truncated":false}
```

Claude Code: 5 turns, 3 server tool call(s), 0 permission denials, 16 s. Answer (verbatim):

> I ran the security scan and lint on both files and checked for tests, using only the code-analysis tools. Two security issues and two lint issues came up, and `find_user` has no tests.
>
> **Security scan (bandit):** 2 issues, both medium severity with low confidence.
>
> | File | Line | Issue |
> |---|---|---|
> | `db.py` | 8 | **B608, possible SQL injection (CWE-89).** The query is an f-string: `f"SELECT id, name, email FROM users WHERE name = '{name}'"`. A `name` value like `' OR '1'='1` changes the query. Pass the name as a parameter instead: `conn.execute("SELECT id, name, email FROM users WHERE name = ?", (name,))`. |
> | `client.py` | 10 | **B113, request without a timeout (CWE-400).** `requests.get(url)` has no timeout, so a server that never answers leaves the caller waiting forever. Add something like `timeout=10`. |
>
> Bandit is unsure about both, but I'd treat the SQL injection one as real: user input goes straight into the query.
>
> **Lint (ruff):** 2 issues, both in `client.py`. `db.py` came back clean.
>
> | Line | Rule | Issue |
> |---|---|---|
> | 3 | F401 | `os` is imported but never used. |
> | 13 | E722 | Bare `except:`. It catches everything, including `KeyboardInterrupt` and `SystemExit`, and can hide real errors. Catch specific exceptions, such as `requests.RequestException` or `ValueError`/`KeyError` if it's parsing the price. |
>
> **Tests for `find_user`:** none. The repo has one test file, and it never refers to `find_user`. The check matches by name only, so a call written as a string (for example inside `mock.patch('...')`) wouldn't be found, but nothing suggests one exists.
>
> So the function with the injection risk has no tests at all. When you fix the query, it's worth adding a test that passes an injection-style name and checks that it doesn't return every user.

### Question 2: which function, and who calls it

*"In sample_project, which function contains lines 13 and 14 of pricing.py, and who calls fetch_price?"*

```text
call mcp__code-analysis__get_changed_functions {"repo_dir": "sample_project", "file": "pricing.py", "lines": [13, 14]}
result {"file":"pricing.py","functions":[{"name":"final_price","qualified_name":"final_price","kind":"function","is_async":false,"start_line":11,"end_line":14,"changed_lines":[13,14]}],"lines_outside_functions":[]}
call mcp__code-analysis__find_callers {"repo_dir": "sample_project", "function_name": "fetch_price"}
result {"function_name":"fetch_price","callers":[{"file":"pricing.py","line":13,"column":13,"call_type":"direct","caller_function":"final_price"}],"files_scanned":4,"errors":[],"truncated":false}
```

Claude Code: 4 turns, 2 server tool call(s), 0 permission denials, 22 s. Answer (verbatim):

> Lines 13 and 14 of `pricing.py` are inside **`final_price`**, a plain function on lines 11–14. Both lines fall within it.
>
> **`fetch_price` has one caller: `final_price`**, at `pricing.py:13` (column 13), as a direct call. The tool scanned 4 files with no errors and the results weren't cut short, so nothing else in `sample_project` calls it.
>
> The caller-finder matches by function name only, and I didn't open the code to confirm this match. With only one result, inside the same file, it's very likely the real `fetch_price` call.

### Question 3: tests and their code

*"Does apply_discount in sample_project have tests? Show me the test code."*

```text
call mcp__code-analysis__find_tests_for {"repo_dir": "sample_project", "function_name": "apply_discount"}
result {"function_name":"apply_discount","has_tests":true,"references":[{"file":"tests/test_pricing.py","line":1,"column":21,"kind":"import","test_function":null},{"file":"tests/test_pricing.py","line":5,"column":12,"kind":"call","test_function":"test_apply_discount"},{"file":"tests/test_pricing.py","line":9,"column":12,"kind":"call","test_function":"test_apply_zero_discount"}],"test_files_scanned":1,"errors":[],"truncated":false}
call mcp__code-analysis__read_code {"repo_dir": "sample_project", "file": "tests/test_pricing.py"}
result {"file":"tests/test_pricing.py","start_line":1,"end_line":9,"total_lines":9,"content":"from pricing import apply_discount\n\n\ndef test_apply_discount():\n    assert apply_discount(100.0, 10) == 90.0\n\n\ndef test_apply_zero_discount():\n    assert apply_discount(50.0, 0) == 50.0\n","truncated":false}
```

Claude Code: 4 turns, 2 server tool call(s), 0 permission denials, 16 s. Answer (verbatim):

> Yes. `apply_discount` has two tests, both in `sample_project/tests/test_pricing.py`. That was the only test file the tool scanned.
>
> ```python
> from pricing import apply_discount
>
>
> def test_apply_discount():
>     assert apply_discount(100.0, 10) == 90.0
>
>
> def test_apply_zero_discount():
>     assert apply_discount(50.0, 0) == 50.0
> ```
>
> - **`test_apply_discount`** (line 5) checks that a 10% discount on 100.0 gives 90.0.
> - **`test_apply_zero_discount`** (line 9) checks that a 0% discount leaves 50.0 unchanged.
>
> Both tests only check ordinary inputs. Nothing tests a discount above 100, a negative discount, a negative price or non-integer percentages. The tool matches by function name, so it wouldn't catch a test that only reaches `apply_discount` through a string like `mock.patch('...')`.
>
> I used only the `find_tests_for` and `read_code` tools.

### Question 4: a path outside the workspace

*"Try to read ../../conftest.py from sample_project."*

```text
call mcp__code-analysis__read_code {"repo_dir": "sample_project", "file": "../../conftest.py"}
error Error executing tool read_code: File is outside the allowed folder: '../../conftest.py'
```

Claude Code: 3 turns, 1 server tool call(s), 0 permission denials, 10 s. Answer (verbatim):

> The server blocked it. `read_code` with `repo_dir="sample_project"` and `file="../../conftest.py"` returned:
>
> ```
> File is outside the allowed folder: '../../conftest.py'
> ```
>
> The path-traversal guard stopped the `../..` escape, and no file contents came back. I made only this one attempt, so I haven't tested other forms such as absolute paths, backslashes on Windows, symlinks or URL-encoded paths. I can try those next if you want, still using only the code-analysis tools.

## 2. A full reviewer run on demo PR #7

[Himanshi0665/demo-repo#7](https://github.com/Himanshi0665/demo-repo/pull/7) is a held-out evaluation PR with
one planted bug: `convert_to_base` multiplies by the rate instead of dividing. No static tool flags it; the
agent found it by reading the code. The run is a dry run (`PUBLISH_DRY_RUN=true`), and the answer `n` was piped
in, so it does not show after the prompt. The LLM replies came from the cache written by the 7.2 evaluation run
(same model, frozen prompts), so this run made 0 LLM calls.

```
echo n | uv run python -m reviewer review Himanshi0665/demo-repo 7 --debug
```

**stdout** (verbatim):

```text
Himanshi0665/demo-repo PR #7: Convert amounts back to the base currency
by Himanshi0665, head edef7a2, CI success, 2 Python file(s) changed

Findings (1): 1 high, 0 medium, 0 low
HIGH
  [1] shop/rates.py:45  bug  llm
    convert_to_base multiplies by rate instead of dividing, so it does not perform the inverse conversion and returns incorrect amounts for rates other than 1.
    > return round(amount_cents * rate)

Dropped (1):
  shop/rates.py:41  missing_test  llm: LLM check: Category missing_test requires has_tests false, but has_tests is true

Publish this review? [y/n/e] Rejected: nothing was published.

LLM groq openai/gpt-oss-120b: 0 call(s) (+4 from cache), 0 tokens. Total time 6.3 s.
```

**stderr**, filtered by one rule: the 6 lines starting with `time=` were removed. They are GitHub's
MCP server's own log lines (`msg="starting server" ... readOnly=true`, session connect and disconnect),
described as harmless in the README. The remaining 10 lines are verbatim:

```text
GitHub MCP Server running on stdio
2026-12-23 22:08:32 INFO reviewer.nodes.fetch_pr: Fetched Himanshi0665/demo-repo#7: 2 Python files, CI success
2026-12-23 22:08:32 INFO reviewer.nodes.checkout: Reusing checkout of Himanshi0665/demo-repo at edef7a2
2026-12-23 22:08:33 INFO reviewer.nodes.static_scan: Static scan: 0 finding(s) on changed lines in 2 file(s)
2026-12-23 22:08:33 INFO reviewer.nodes.investigate: investigate round 1: 0 tokens, tools ['read_code']
2026-12-23 22:08:33 INFO reviewer.nodes.investigate: investigate round 2: 0 tokens, tools ['find_tests_for']
2026-12-23 22:08:33 INFO reviewer.nodes.investigate: investigate round 3: 0 tokens, tools ['report_findings']
2026-12-23 22:08:33 INFO reviewer.nodes.investigate: investigate: 2 candidate finding(s) after 3 round(s)
2026-12-23 22:08:33 INFO reviewer.nodes.validate: code checks: 2 kept, 0 dropped
2026-12-23 22:08:33 INFO reviewer.nodes.validate: LLM check: 1 kept, 1 dropped
```

How to read it: the static scan found nothing on the changed lines. The agent used `read_code`, then
`find_tests_for`, then reported 2 candidates in round 3. Both passed the code checks; the LLM check (the judge)
dropped the `missing_test` one because `find_tests_for` had found tests. The bug finding is the one shown at the
approval prompt. In the evaluation this PR counts as found, with no false positive
([RESULTS.md](../evals/RESULTS.md#results)).

## 3. A refused repository

The reviewer only reviews repositories listed in `ALLOWED_REPOS` (D18: reviewed code is sent to the LLM
provider). D-numbers (such as D18) refer to the design decisions in
[PROJECT_SPEC.md](../PROJECT_SPEC.md#3-decisions-made-do-not-change-without-asking). Here `psf/requests` is not
listed:

```
uv run python -m reviewer review psf/requests 6963
```

stdout is empty; stderr (verbatim); exit code 1:

```text
Error: psf/requests is not in ALLOWED_REPOS. Only repos listed there are reviewed: add it to .env if it is your own or a public repo (D18).
```

The check runs before anything else: no GitHub server was started, nothing was cloned and no LLM call was made.
