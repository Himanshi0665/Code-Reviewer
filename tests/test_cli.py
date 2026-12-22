"""4.5: the command line. run_review is replaced, so nothing starts and nothing touches the network."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from reviewer import cli
from reviewer.config import ConfigError
from reviewer.mcp_clients import MCPConnectionError, MCPToolError
from reviewer.nodes.checkout import CheckoutError
from reviewer.nodes.fetch_pr import FetchPRError, GitHubAuthError, PRNotFoundError
from reviewer.nodes.static_scan import StaticScanError
from reviewer.state import Finding, PRInfo, PRRef

PR1 = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)
SHA = "f9a83a2c88ab287eb1cb8a0e48f07b75d182da23"
B608 = Finding(file="shop/catalog.py", line=55, category="security", severity="medium",
               message="B608 hardcoded_sql_expressions: Possible SQL injection.",
               evidence="f\"SELECT ... WHERE name = '{name}'\"", source="bandit", rule_id="B608")


def final_state(findings=(), title="Add exact name lookup to the catalog", files=("shop/catalog.py",)):
    return {
        "pr": PR1,
        "pr_info": PRInfo(title=title, author="Himanshi0665", head_sha=SHA, base_ref="main",
                          url="https://github.com/Himanshi0665/demo-repo/pull/1", ci_status="success"),
        "changed_files": list(files), "changed_lines": {}, "repo_dir": f"demo-repo-{SHA}",
        "static_findings": list(findings),
    }


@pytest.fixture
def env(monkeypatch, tmp_path):
    """No .env, an allow-list with demo-repo, and a fake run_review that records its calls."""
    monkeypatch.chdir(tmp_path)  # load_settings() reads ./.env; there is none here
    for key in ("GITHUB_READ_TOKEN", "GITHUB_WRITE_TOKEN", "GITHUB_MCP_SERVER_PATH", "WORKSPACE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ALLOWED_REPOS", "Himanshi0665/demo-repo")
    calls = []
    result = {"state": final_state([B608]), "error": None}

    async def fake_run_review(settings, pr):
        calls.append(pr)
        if result["error"]:
            raise result["error"]
        return result["state"]

    monkeypatch.setattr(cli, "run_review", fake_run_review)
    return SimpleNamespace(calls=calls, result=result)


def test_review_prints_the_findings(env, capsys):
    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    out = capsys.readouterr().out
    assert env.calls == [PR1]
    assert out == (
        "Himanshi0665/demo-repo PR #1: Add exact name lookup to the catalog\n"
        "by Himanshi0665, head f9a83a2, CI success, 1 Python file(s) changed\n"
        "\n"
        "Static findings (1):\n"
        "  shop/catalog.py:55  security/medium  bandit B608\n"
        "    B608 hardcoded_sql_expressions: Possible SQL injection.\n"
        "    > f\"SELECT ... WHERE name = '{name}'\"\n"
    )


def test_no_findings(env, capsys):
    env.result["state"] = final_state([])

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    assert capsys.readouterr().out.endswith("\nStatic findings: none\n")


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
    del state["repo_dir"], state["static_findings"]  # the graph stopped after fetch_pr
    env.result["state"] = state

    assert cli.main(["review", "Himanshi0665/demo-repo", "1"]) == 0

    assert capsys.readouterr().out.splitlines()[-2:] == [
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
    assert "  shop/x\\x1b[2J.py:3  bug/low  ruff E722" in out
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
