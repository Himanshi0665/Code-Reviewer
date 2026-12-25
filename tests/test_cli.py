"""4.5/5.6/6.1: the command line. run_review is replaced, so nothing starts and nothing touches the network.
`input` is replaced too: answers come from a list."""

import itertools
import json
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from reviewer import cli, publisher
from reviewer.ci import REVIEW_FILE, SUMMARY_FILE, PreparedReview, read_prepared
from reviewer.config import ConfigError
from reviewer.llm import LLMError
from reviewer.mcp_clients import MCPConnectionError, MCPToolError
from reviewer.nodes.checkout import CheckoutError
from reviewer.nodes.fetch_pr import FetchPRError, GitHubAuthError, PRNotFoundError
from reviewer.nodes.static_scan import StaticScanError
from reviewer.publisher import build_review, format_dry_run, review_payload
from reviewer.state import DroppedFinding, Finding, PostedReview, PRInfo, PRRef

PR1 = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)
SHA = "f9a83a2c88ab287eb1cb8a0e48f07b75d182da23"
B608 = Finding(file="shop/catalog.py", line=55, category="security", severity="medium",
               message="B608 hardcoded_sql_expressions: Possible SQL injection.",
               evidence="f\"SELECT ... WHERE name = '{name}'\"", source="bandit", rule_id="B608")


def final_state(findings=(), title="Add exact name lookup to the catalog", files=("shop/catalog.py",), dropped=()):
    return {
        "pr": PR1,
        "pr_info": PRInfo(title=title, author="Himanshi0665", head_sha=SHA, base_ref="main",
                          url="https://github.com/Himanshi0665/demo-repo/pull/1", ci_status="success"),
        "changed_files": list(files), "changed_lines": {}, "repo_dir": f"demo-repo-{SHA}",
        "static_findings": [f for f in findings if f.source != "llm"],
        "final_findings": list(findings),
        "dropped_findings": list(dropped),
    }


@pytest.fixture
def env(monkeypatch, tmp_path):
    """No .env, an allow-list with demo-repo, and a fake run_review that records its calls."""
    monkeypatch.chdir(tmp_path)  # load_settings() reads ./.env; there is none here
    for key in ("GITHUB_READ_TOKEN", "GITHUB_WRITE_TOKEN", "GITHUB_MCP_SERVER_PATH", "WORKSPACE_DIR",
                "PUBLISH_DRY_RUN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ALLOWED_REPOS", "Himanshi0665/demo-repo")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_TESTONLY_cli_key_0123456789")
    monkeypatch.setenv("LLM_CACHE", "false")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    calls, answers, prompts = [], ["y"], []
    result = {"state": final_state([B608]), "error": None, "publish": False, "posted": None}

    async def fake_run_review(settings, pr, llm, ask):
        """Like run_review: asks only when there are findings, then sets the approval."""
        calls.append(pr)
        llm.calls, llm.cache_hits, llm.tokens = 3, 2, 4660  # as if the review used the LLM
        if result["error"]:
            raise result["error"]
        state = dict(result["state"])
        if state["changed_files"] and state["final_findings"]:
            state["approval"] = ask(state)
        if result["publish"] and state.get("approval") == "approved":  # the real dry-run publish node (6.3)
            state["review"] = build_review(state)
        if result["posted"] and state.get("approval") == "approved":  # as if posted to GitHub (6.4)
            state["review"], state["posted"] = build_review(state), result["posted"]
        return state

    def fake_input(prompt):
        prompts.append(prompt)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    # start, prompt shown, answer given, end: 64.06 s in all, 40 s of it at the prompt
    clock = itertools.cycle([100.0, 110.0, 150.0, 164.06])
    monkeypatch.setattr(cli, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cli, "run_review", fake_run_review)
    monkeypatch.setattr("builtins.input", fake_input)
    return SimpleNamespace(calls=calls, result=result, answers=answers, prompts=prompts)


def test_review_prints_the_findings(env, capsys):
    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert env.calls == [PR1]
    assert out == (
        "Himanshi0665/demo-repo PR #1: Add exact name lookup to the catalog\n"
        "by Himanshi0665, head f9a83a2, CI success, 1 Python file(s) changed\n"
        "\n"
        "Findings (1): 0 high, 1 medium, 0 low\n"
        "MEDIUM\n"
        "  [1] shop/catalog.py:55  security  bandit B608\n"
        "    B608 hardcoded_sql_expressions: Possible SQL injection.\n"
        "    > f\"SELECT ... WHERE name = '{name}'\"\n"
        "\n"
        "Approved. Dry run (PUBLISH_DRY_RUN=true): nothing was posted.\n"
        "\n"
        "LLM groq openai/gpt-oss-120b: 3 call(s) (+2 from cache), 4,660 tokens. Total time 24.1 s.\n"
    )
    assert env.prompts == ["Publish this review? [y/n/e] "]  # the 40 s at the prompt are not in the total


@pytest.mark.parametrize("answer", ["y", "n"])
def test_dry_run_review_is_printed_only_after_approval(env, capsys, answer):
    """6.3: after "Approved", exactly what would be posted, through safe() (the zero-width space shows)."""
    finding = B608.model_copy(update={"message": "Ask @alice \x1b[31m"})
    env.result.update(state={**final_state([finding]), "changed_lines": {"shop/catalog.py": [55]}}, publish=True)
    env.answers[:] = [answer]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    expected = cli.safe(format_dry_run(build_review(env.result["state"])), keep_newlines=True)
    if answer == "y":
        assert f"nothing was posted.\n\n{expected}\n\nLLM groq" in out
        assert "Ask \\@\\u200balice \\\\x1b\\[31m" in out  # escaped markdown, visible ZWSP and ESC
        assert "\x1b" not in out and "\u200b" not in out
    else:
        assert "Review summary" not in out


def test_real_publishing_needs_the_write_token_before_anything_starts(env, capsys, monkeypatch):
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1

    assert env.calls == []  # run_review (and so the servers and the LLM) never started
    assert capsys.readouterr().err == "Error: Missing required setting: GITHUB_WRITE_TOKEN (add it to .env)\n"


def test_real_publishing_asks_to_post_and_prints_the_link(env, capsys, monkeypatch):
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", "github_pat_TESTONLY_cli_write_0123456789abcdef")
    url = "https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-9"
    env.result["posted"] = PostedReview(id=9, url=url)

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert env.prompts == ["Post this review to GitHub? [y/n/e] "]
    assert f"\nPublished: {url}\n" in out
    assert "Dry run" not in out and "Review summary" not in out  # the dry-run text is not printed
    assert "github_pat_" not in out


def test_real_publishing_rejected_posts_nothing(env, capsys, monkeypatch):
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", "github_pat_TESTONLY_cli_write_0123456789abcdef")
    env.result["posted"] = PostedReview(id=9, url="https://github.com/x/y/pull/1")
    env.answers[:] = ["n"]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert "Rejected: nothing was published." in out and "Published" not in out


def test_no_findings(env, capsys):
    env.result["state"] = final_state([])

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    assert "\nFindings: none\n\nNothing to publish.\n\nLLM groq" in capsys.readouterr().out


def test_allowed_repo_names_ignore_case(env):
    assert cli.main(["review", "himanshi0665/DEMO-REPO", "1"]) == 0
    assert len(env.calls) == 1


@pytest.mark.parametrize("repo", ["Himanshi0665/other-repo", "someone/demo-repo", "psf/requests"])
def test_repo_not_allowed_is_refused_before_anything_starts(env, capsys, repo):
    assert cli.main(["review", repo, "1"]) == 1

    assert env.calls == []  # run_review (which starts the servers) never called
    err = capsys.readouterr().err
    assert err.splitlines()[-1] == (f"Error: {repo} is not in ALLOWED_REPOS. Only repos listed there are reviewed: "
                                    "add it to .env if it is your own or a public repo (D18).")


def test_empty_allow_list_refuses_everything(env, monkeypatch):
    monkeypatch.delenv("ALLOWED_REPOS")

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1
    assert env.calls == []


@pytest.mark.parametrize("args", [
    ["review", "demo-repo", "1"],  # no owner
    ["review", "a/b/c", "1"],  # repo name with a slash
    ["review", "-bad/repo", "1"],
    ["review", "o/..", "1"],
    ["review", "o/r", "0"],
    ["review", "o/r", "-3"],
    ["review", "o/r", "seven"],
    ["review", "o/r"],
    [],
])
def test_bad_arguments_exit_2_without_starting(env, args):
    with pytest.raises(SystemExit) as info:
        cli.main(args)

    assert info.value.code == 2
    assert env.calls == []


@pytest.mark.parametrize("error", [
    ConfigError("Missing required setting: GITHUB_READ_TOKEN (add it to .env)"),
    MCPConnectionError("Could not start the github MCP server. Check GITHUB_MCP_SERVER_PATH in .env "
                       "(see docs/github_server.md)."),
    MCPConnectionError("run_lint failed: the MCP server stopped responding (Request 'tools/call' timed out)"),
    PRNotFoundError("PR Himanshi0665/demo-repo#999 was not found. Check the PR number, and that the repository "
                    "exists and is public (D18)."),
    GitHubAuthError("GitHub rejected the read token (invalid or expired). Create a new one "
                    "(see docs/github_server.md)."),
    MCPToolError("pull_request_read failed: not found"),
    FetchPRError("Unexpected get response for Himanshi0665/demo-repo#1"),
    CheckoutError("Could not check out Himanshi0665/demo-repo at f9a83a2: fatal: not our ref"),
    StaticScanError("Unexpected run_lint response"),
    LLMError("groq rate limit reached (HTTP 429) after 2 retries; try again later"),
])
def test_known_errors_are_one_line_and_exit_1(env, capsys, error):
    env.result["error"] = error

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[-1] == f"Error: {error}"
    assert "Traceback" not in captured.err


def test_unexpected_error_is_not_hidden(env):
    env.result["error"] = RuntimeError("a bug")

    with pytest.raises(RuntimeError, match="a bug"):
        cli.main(["review", "Himanshi0665/demo-repo", "1"])


def test_invalid_env_is_a_known_error(env, monkeypatch, capsys):
    monkeypatch.setenv("ALLOWED_REPOS", "not a repo")

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1
    last = capsys.readouterr().err.splitlines()[-1]
    assert last == "Error: Invalid settings in .env: ALLOWED_REPOS: each entry must look like owner/repo"  # 4.6


def test_no_python_files_is_a_normal_result(env, capsys):
    state = final_state(files=())
    del state["repo_dir"], state["static_findings"], state["final_findings"], state["dropped_findings"]
    env.result["state"] = state  # the graph stopped after fetch_pr

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    assert capsys.readouterr().out.splitlines()[-4:-2] == [
        "", "No Python files changed in this PR; nothing to review (only .py files are reviewed, D13)."]


def test_ctrl_c_prints_one_line(env, capsys):
    env.result["error"] = KeyboardInterrupt()

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 130

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[-1] == "Interrupted: review stopped."
    assert "Traceback" not in captured.err


# --- untrusted text (D14) -------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, shown", [
    ("plain title", "plain title"),
    ("red \x1b[31mtitle\x1b[0m", "red \\x1b[31mtitle\\x1b[0m"),
    ("clear\x1b[2J\x1b[H", "clear\\x1b[2J\\x1b[H"),
    ("bell\x07 and \r carriage", "bell\\x07 and \\r carriage"),
    ("bidi \u202eevil\u202c", "bidi \\u202eevil\\u202c"),
    ("tab\there", "tab\\there"),
    ("two\nlines", "two\\nlines"),
    ("café 🚀 中文", "café 🚀 中文"),
])
def test_safe_escapes_control_characters(text, shown):
    assert cli.safe(text) == shown


def test_safe_can_keep_newlines_only():
    assert cli.safe("a\nb\x1b", keep_newlines=True) == "a\nb\\x1b"


def test_every_printed_pr_text_is_escaped(env, capsys):
    hostile = Finding(file="shop/x\x1b[2J.py", line=3, category="bug", severity="low",
                      message="E722 bare-except: \x1b]0;pwned\x07", evidence="except:  # \x1b[8m\nhidden",
                      source="ruff", rule_id="E722")
    env.result["state"] = final_state([hostile], title="Fix \x1b[1Atypo")
    env.result["state"]["pr_info"] = env.result["state"]["pr_info"].model_copy(update={"author": "me\x1b[0m"})

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "PR #1: Fix \\x1b[1Atypo" in out
    assert "by me\\x1b[0m," in out
    assert "  [1] shop/x\\x1b[2J.py:3  bug  ruff E722" in out
    assert "    > except:  # \\x1b[8m\n    > hidden" in out  # evidence keeps its line breaks


def test_error_text_is_escaped(env, capsys):
    env.result["error"] = CheckoutError("Could not check out x: fatal: \x1b[2J")

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1
    assert "\x1b" not in capsys.readouterr().err


# --- python -m reviewer ---------------------------------------------------------------------------------------


def test_module_entry_point_help():
    done = subprocess.run([sys.executable, "-m", "reviewer", "review", "--help"], capture_output=True, text=True,
                          timeout=60, check=False)

    assert done.returncode == 0
    assert "owner/repo" in done.stdout and "ALLOWED_REPOS" in done.stdout


# --- 5.6: severity groups, stats, --debug ---------------------------------------------------------------------


def llm_finding(line, severity, category="bug", file="shop/orders.py"):
    return Finding(file=file, line=line, category=category, severity=severity, message=f"m{line}",
                   evidence=f"e{line}", source="llm")


def test_findings_are_grouped_by_severity(env, capsys):
    findings = [llm_finding(9, "low"), B608, llm_finding(68, "high", "error_handling"), llm_finding(3, "high")]
    env.result["state"] = final_state(findings)

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[3] == "Findings (4): 2 high, 1 medium, 1 low"
    headers = [(i, line) for i, line in enumerate(out) if line in ("HIGH", "MEDIUM", "LOW")]
    assert [h for _, h in headers] == ["HIGH", "MEDIUM", "LOW"]
    firsts = [out[i + 1] for i, _ in headers]
    assert firsts == ["  [1] shop/orders.py:3  bug  llm", "  [3] shop/catalog.py:55  security  bandit B608",
                      "  [4] shop/orders.py:9  bug  llm"]
    assert "  [2] shop/orders.py:68  error_handling  llm" in out  # numbered across the groups


def test_dropped_findings_only_with_debug(env, capsys):
    repeat = llm_finding(55, "high", "security", file="shop/catalog.py")
    dropped = [DroppedFinding(finding=repeat, reason="duplicate of bandit B608 at shop/catalog.py:55"),
               DroppedFinding(finding=llm_finding(7, "low"), reason="LLM check: \x1b[2Jweak")]
    env.result["state"] = final_state([B608], dropped=dropped)

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0
    assert "Dropped" not in capsys.readouterr().out

    env.answers.append("y")
    assert cli.main(["review", "Himanshi0665/demo-repo", "1", "--debug"]) == 0
    out = capsys.readouterr().out
    assert ("\nDropped (2):\n"
            "  shop/catalog.py:55  security  llm: duplicate of bandit B608 at shop/catalog.py:55\n"
            "  shop/orders.py:7  bug  llm: LLM check: \\x1b[2Jweak\n") in out


def test_debug_with_nothing_dropped(env, capsys):
    assert cli.main(["review", "Himanshi0665/demo-repo", "1", "--debug"]) == 0
    assert "\nDropped: none\n" in capsys.readouterr().out


def test_missing_llm_key_is_reported_before_anything_starts(env, monkeypatch, capsys):
    monkeypatch.delenv("GROQ_API_KEY")

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1

    assert env.calls == []
    assert capsys.readouterr().err.splitlines()[-1].startswith("Error: Missing required setting: GROQ_API_KEY")


# --- 6.1: approval prompt -------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["y", "Y", "yes", "YES", " Yes "])
def test_yes_approves(env, capsys, answer):
    env.answers[:] = [answer]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    assert "Approved. Dry run (PUBLISH_DRY_RUN=true): nothing was posted." in capsys.readouterr().out


@pytest.mark.parametrize("answer", ["n", "N", "no", "No", "NO"])
def test_no_rejects(env, capsys, answer):
    env.answers[:] = [answer]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert "Rejected: nothing was published." in out and "Approved" not in out


def test_other_answers_ask_again(env, capsys):
    env.answers[:] = ["", "maybe", "x", "yess", "n"]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert len(env.prompts) == 5 and out.count("Please answer y, n or e.") == 4
    assert "Rejected: nothing was published." in out


def test_end_of_input_means_no(env, capsys):
    env.answers[:] = [EOFError()]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert "No answer (end of input): treated as no." in out and "Rejected: nothing was published." in out


def test_ctrl_c_at_the_prompt_prints_one_line(env, capsys):
    env.answers[:] = [KeyboardInterrupt()]

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 130

    captured = capsys.readouterr()
    assert captured.err.splitlines()[-1] == "Interrupted: review stopped." and "Traceback" not in captured.err
    assert "Approved" not in captured.out and "Rejected" not in captured.out


def test_report_is_shown_before_the_question_and_escaped(env, capsys, monkeypatch):
    hostile = Finding(file="shop/x.py", line=3, category="bug", severity="low", message="m \x1b[2J\u202e",
                      evidence="e", source="llm")
    env.result["state"] = final_state([hostile], title="T \x1b[1A")
    shown = []

    def answer_after_looking(prompt):
        shown.append(capsys.readouterr().out)  # what is on the screen when the question comes
        return "n"

    monkeypatch.setattr("builtins.input", answer_after_looking)

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    (before,) = shown
    assert "PR #1: T \\x1b[1A" in before and "m \\x1b[2J\\u202e" in before  # D14 escaping, as before
    assert "\x1b" not in before and "\u202e" not in before


def test_no_question_without_findings(env, capsys):
    env.result["state"] = final_state([])

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    assert env.prompts == []


def test_publish_error_is_one_line(env, capsys):
    env.result["error"] = cli.PublishError("GitHub refused the review (HTTP 422, validation failed): \x1b[2J. "
                                           "Nothing was posted.")

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 1

    assert capsys.readouterr().err.splitlines()[-1] == (  # GitHub's text is escaped like all untrusted text
        "Error: GitHub refused the review (HTTP 422, validation failed): \\x1b[2J. Nothing was posted.")


# --- 6.2: edit dialog ---------------------------------------------------------------------------------------------


def reader(*answers):
    """read() for the dialog: gives the answers in turn (an exception is raised), records the prompts."""
    queue, prompts = list(answers), []

    def read(prompt):
        prompts.append(prompt)
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    read.prompts = prompts
    return read


LOW, HIGH = llm_finding(9, "low"), llm_finding(3, "high")  # in final_findings as [LOW, B608, HIGH]
SHOWN = [LOW, B608, HIGH]  # shown as [1] HIGH, [2] B608 (medium), [3] LOW


def test_display_order_is_severity_then_file_then_line():
    assert cli.display_order(SHOWN) == [2, 1, 0]


def test_edit_dialog_maps_shown_numbers_to_positions():
    read = reader("3, 2", "1", "Better text.", "")

    edit = cli.edit_dialog(SHOWN, read)

    assert edit == {"remove": [0, 1], "messages": [[2, "Better text."]]}  # [3] = LOW at 0, [2] = B608 at 1
    assert read.prompts == [cli.REMOVE_PROMPT, cli.EDIT_PROMPT, "New message for [1]: ", cli.EDIT_PROMPT]


def test_edit_dialog_asks_again_after_mistakes(capsys):
    read = reader("4", "two", "", "0", "1 2", "x", "2", "", "")

    edit = cli.edit_dialog(SHOWN, read)

    out = capsys.readouterr().out
    assert out.count("Please give numbers from 1 to 3, or press Enter.") == 2
    assert out.count("Please give one number from 1 to 3, or press Enter.") == 3
    assert "Empty message: the old one is kept." in out
    assert edit == {"remove": [], "messages": []}


def test_a_removed_finding_cannot_be_edited(capsys):
    edit = cli.edit_dialog(SHOWN, reader("1", "1", ""))

    assert "[1] is being removed." in capsys.readouterr().out
    assert edit == {"remove": [2], "messages": []}


def test_edit_with_no_changes_asks_again(capsys):
    state = final_state(SHOWN)

    answer = cli.ask_approval(state, read=reader("e", "", "", "n"))

    assert answer == "rejected" and "No changes." in capsys.readouterr().out


def test_ask_returns_the_edit():
    answer = cli.ask_approval(final_state(SHOWN), read=reader("E", "2", "", "y"))

    assert answer == {"remove": [1], "messages": []}  # resumed as an edit; the graph asks again afterwards


def test_end_of_input_during_an_edit_means_no(capsys):
    answer = cli.ask_approval(final_state(SHOWN), read=reader("edit", "1", "1", EOFError()))

    assert answer == "rejected"
    assert "No answer (end of input): treated as no." in capsys.readouterr().out


def test_ctrl_c_during_an_edit_is_not_swallowed():
    with pytest.raises(KeyboardInterrupt):
        cli.ask_approval(final_state(SHOWN), read=reader("e", KeyboardInterrupt()))


def test_numbers_in_the_report_match_the_dialog(capsys):
    cli.ask_approval(final_state(SHOWN), read=reader("n"))

    out = capsys.readouterr().out
    assert out.index("[1] shop/orders.py:3") < out.index("[2] shop/catalog.py:55") < out.index("[3] shop/orders.py:9")


# --- 9.1: prepare and post (non-interactive mode) -------------------------------------------------------------------

POSTED_URL = "https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-9"
WRITE_TOKEN = "github_pat_TESTONLY_cli_prepare_0123456789abcdef"


@pytest.fixture
def github(monkeypatch):
    """GitHub for post: every request the publisher makes is recorded and answered 200; real network fails."""
    requests = []

    def answer(request):
        requests.append(request)
        return httpx.Response(200, json={"id": 9, "html_url": POSTED_URL})

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(answer)
        return real_client(*args, **kwargs)

    async def no_network(self, request):
        raise AssertionError(f"real network access: {request.method} {request.url}")

    monkeypatch.setattr(publisher.httpx, "AsyncClient", client)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    return requests


def inline_state():
    state = final_state([B608])
    state["changed_lines"] = {"shop/catalog.py": [55]}
    return state


def prepare(tmp_path, *extra):
    return cli.main(["prepare", "Himanshi0665/demo-repo", "1", "--out", str(tmp_path / "out"), *extra])


def test_prepare_saves_the_review_and_never_asks_or_posts(env, capsys, tmp_path):
    env.result["state"] = inline_state()
    env.result["posted"] = PostedReview(id=1, url=POSTED_URL)  # the fake would "post" only after an approval
    assert prepare(tmp_path) == 0
    out = capsys.readouterr().out
    assert env.prompts == []  # nobody was asked
    assert "Published" not in out and "Saved the review to" in out
    saved = read_prepared(tmp_path / "out" / REVIEW_FILE)
    assert saved == PreparedReview(pr=PR1, head_sha=SHA, review=build_review(inline_state()))
    summary = (tmp_path / "out" / SUMMARY_FILE).read_text(encoding="utf-8")
    assert saved.review.body in summary and saved.review.comments[0].body in summary
    assert "LLM groq" in summary and "3 call(s) (+2 from cache)" in out


def test_prepare_answers_rejected(env, tmp_path, monkeypatch):
    seen = []

    async def run_review(settings, pr, llm, ask):
        state = inline_state()
        seen.append(ask(state))
        return {**state, "approval": seen[-1]}

    monkeypatch.setattr(cli, "run_review", run_review)
    assert prepare(tmp_path) == 0
    assert seen == ["rejected"]


@pytest.mark.parametrize("state", [final_state([]), final_state([], files=())], ids=["no findings", "no .py files"])
def test_prepare_without_a_review_writes_no_review_file_and_deletes_an_old_one(env, capsys, tmp_path, state):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / REVIEW_FILE).write_text("an old review", encoding="utf-8")
    env.result["state"] = state
    assert prepare(tmp_path) == 0
    assert not (tmp_path / "out" / REVIEW_FILE).exists()
    assert (tmp_path / "out" / SUMMARY_FILE).exists()
    assert cli.PREPARED_NOTHING in capsys.readouterr().out


def test_prepare_refuses_a_repo_not_allowed_before_anything_starts(env, capsys, tmp_path):
    assert cli.main(["prepare", "someone/else", "1", "--out", str(tmp_path / "out")]) == 1
    assert env.calls == []
    assert "not in ALLOWED_REPOS" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_prepare_needs_out(env):
    with pytest.raises(SystemExit) as info:
        cli.main(["prepare", "Himanshi0665/demo-repo", "1"])
    assert info.value.code == 2


def test_prepare_error_is_one_line(env, capsys, tmp_path):
    env.result["error"] = FetchPRError("PR not found")
    assert prepare(tmp_path) == 1
    assert capsys.readouterr().err.strip() == "Error: PR not found"


def saved_review(env, tmp_path):
    env.result["state"] = inline_state()
    assert prepare(tmp_path) == 0
    return tmp_path / "out" / REVIEW_FILE


def test_post_dry_run_prints_and_never_calls_github(env, capsys, tmp_path, github):
    path = saved_review(env, tmp_path)
    capsys.readouterr()
    assert cli.main(["post", str(path)]) == 0  # PUBLISH_DRY_RUN is not set: the default (true)
    out = capsys.readouterr().out
    assert github == []
    review = read_prepared(path).review
    assert safe_text(format_dry_run(review)) in out and cli.POST_DRY_RUN in out


def safe_text(text):
    return cli.safe(text, keep_newlines=True)


def test_post_sends_exactly_the_review_shown_in_the_summary(env, capsys, tmp_path, github, monkeypatch):
    path = saved_review(env, tmp_path)
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", WRITE_TOKEN)
    assert cli.main(["post", str(path)]) == 0
    (request,) = github
    sent = json.loads(request.content)
    assert sent == review_payload(read_prepared(path).review, SHA)
    assert request.url.path == "/repos/Himanshi0665/demo-repo/pulls/1/reviews"
    summary = (tmp_path / "out" / SUMMARY_FILE).read_text(encoding="utf-8")
    assert sent["body"] in summary
    assert all(comment["body"] in summary for comment in sent["comments"])
    assert f"Published: {POSTED_URL}" in capsys.readouterr().out


def test_post_real_needs_the_write_token(env, capsys, tmp_path, github, monkeypatch):
    path = saved_review(env, tmp_path)
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    assert cli.main(["post", str(path)]) == 1
    assert github == []
    assert "GITHUB_WRITE_TOKEN" in capsys.readouterr().err


def test_post_refuses_a_repo_not_allowed(env, capsys, tmp_path, github, monkeypatch):
    path = saved_review(env, tmp_path)
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", WRITE_TOKEN)
    monkeypatch.setenv("ALLOWED_REPOS", "Himanshi0665/other-repo")
    assert cli.main(["post", str(path)]) == 1
    assert github == []
    assert "not in ALLOWED_REPOS" in capsys.readouterr().err


def test_post_bad_file_is_one_line(env, capsys, tmp_path, github):
    bad = tmp_path / REVIEW_FILE
    bad.write_text("{}", encoding="utf-8")
    assert cli.main(["post", str(bad)]) == 1
    err = capsys.readouterr().err.strip()
    assert err.startswith("Error: The review file review.json is not valid") and "\n" not in err
    assert github == []
