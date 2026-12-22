"""4.4: static_scan node. Real bandit and ruff through the in-memory analysis server, plus a fake client for
batching, truncation and bad responses."""

import json
import logging
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest
from mcp import Client

from analysis_server import server
from analysis_server.analyzers.tests_finder import is_test_file as server_is_test_file
from reviewer.diff_parser import changed_lines
from reviewer.mcp_clients import MCPToolError
from reviewer.nodes import static_scan as node
from reviewer.nodes.static_scan import StaticScanError, is_test_file, static_scan
from reviewer.state import Finding

FIXTURES = (Path(__file__).parent / "fixtures").resolve()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def state_for(files, lines, repo_dir="repo"):
    return {"changed_files": files, "changed_lines": lines, "repo_dir": repo_dir}


async def scan_real(state):
    async with Client(server.mcp) as client:
        return (await static_scan(state, client))["static_findings"]


# --- real scanners: demo PR #1 -------------------------------------------------------------------------------


@pytest.fixture
def pr1_state(monkeypatch):
    """PR #1's two changed files (copied from its 4.3 checkout, never run) and its recorded diff."""
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))
    diff = json.loads((FIXTURES / "github" / "pr1.json").read_text(encoding="utf-8"))["get_diff"]["diff"]
    lines = changed_lines(diff)
    return state_for(sorted(lines), lines, repo_dir="demo_pr1")


@pytest.mark.anyio
async def test_demo_pr1_security_bug_is_found(pr1_state):
    findings = await scan_real(pr1_state)

    assert findings == [Finding(
        file="shop/catalog.py", line=55, category="security", severity="medium",
        message="B608 hardcoded_sql_expressions: Possible SQL injection vector through string-based query "
                "construction.",
        evidence="""f"SELECT sku, name, price_cents, stock FROM products WHERE name = '{name}'\"""",
        source="bandit", rule_id="B608",
    )]


@pytest.mark.anyio
async def test_demo_pr1_test_asserts_would_be_reported_without_the_b101_filter(pr1_state, monkeypatch):
    monkeypatch.setattr(node, "TEST_FILE_IGNORED_RULES", frozenset())

    findings = await scan_real(pr1_state)

    assert [(f.file, f.line, f.rule_id) for f in findings] == [
        ("shop/catalog.py", 55, "B608"), ("tests/test_catalog.py", 25, "B101")]


# --- real scanners: rules, filter, errors ----------------------------------------------------------------------

APP = dedent("""\
    import os
    import json


    def load(path):
        try:
            return json.load(open(path))
        except:
            return None


    def check(x):
        assert x > 0
        return x
    """)
TEST_APP = "from app import check\n\n\ndef test_check():\n    assert check(1) == 1\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    (workspace / "repo" / "tests").mkdir(parents=True)
    (workspace / "repo" / "app.py").write_text(APP)
    (workspace / "repo" / "tests" / "test_app.py").write_text(TEST_APP)
    (workspace / "repo" / "broken.py").write_text("def f(:\n    pass\n")
    monkeypatch.setenv("WORKSPACE_DIR", str(workspace))
    return workspace / "repo"


def summary(findings):
    return [(f.file, f.line, f.source, f.rule_id, f.category, f.severity, f.evidence) for f in findings]


@pytest.mark.anyio
async def test_only_issues_on_changed_lines_are_kept(repo):
    # app.py has F401 `os` (line 1), E722 (8) and B101 (13). Line 1 is not changed, so F401 is dropped.
    findings = await scan_real(state_for(["app.py"], {"app.py": [8, 13, 14]}))

    assert summary(findings) == [
        ("app.py", 8, "ruff", "E722", "error_handling", "low", "except:"),
        ("app.py", 13, "bandit", "B101", "security", "low", "assert x > 0"),
    ]


@pytest.mark.anyio
async def test_every_line_changed_gives_every_issue(repo):
    findings = await scan_real(state_for(["app.py"], {"app.py": list(range(1, 15))}))

    assert [(f.line, f.rule_id) for f in findings] == [(1, "F401"), (8, "E722"), (13, "B101")]
    unused = findings[0]
    assert (unused.category, unused.severity, unused.evidence) == ("bug", "low", "import os")
    assert unused.message.startswith("F401 unused-import: ")


@pytest.mark.anyio
async def test_b101_is_dropped_only_in_test_files(repo):
    files = ["app.py", "tests/test_app.py"]
    findings = await scan_real(state_for(files, {"app.py": [13], "tests/test_app.py": [5]}))

    assert [(f.file, f.line, f.rule_id) for f in findings] == [("app.py", 13, "B101")]


@pytest.mark.anyio
async def test_unparsable_file_is_a_warning_and_others_are_still_scanned(repo, caplog):
    caplog.set_level(logging.WARNING, logger="reviewer.nodes.static_scan")

    findings = await scan_real(state_for(["app.py", "broken.py"], {"app.py": [8], "broken.py": [1]}))

    assert [(f.file, f.rule_id) for f in findings] == [("app.py", "E722")]
    assert "run_security_scan could not analyze broken.py; no findings from it" in caplog.messages
    assert "run_lint could not analyze broken.py; no findings from it" in caplog.messages
    assert not any("def f(" in m for m in caplog.messages)  # no code in the log


@pytest.mark.anyio
async def test_no_changed_files_makes_no_calls():
    class NoCalls:
        async def call_tool(self, *args, **kwargs):
            raise AssertionError("no call expected")

    assert await static_scan(state_for([], {}), NoCalls()) == {"static_findings": []}


# --- fake client: batching, truncation, severities, bad responses ---------------------------------------------


def bandit_issue(file, line, test_id="B608", severity="medium"):
    return {"file": file, "line": line, "test_id": test_id, "test_name": "rule", "severity": severity,
            "confidence": "low", "cwe_id": None, "message": "msg", "code": f"{line} code\n"}


def ruff_issue(file, line, code="F401"):
    return {"file": file, "line": line, "column": 1, "end_line": line, "code": code, "name": "rule",
            "message": "msg", "url": None}


class FakeAnalysis:
    """Answers like the analysis server. `security(files)` / `lint(files)` return (issues, truncated)."""

    def __init__(self, files, security=None, lint=None):
        self.files = files  # {path: text}
        self.security = security or (lambda files: ([], False))
        self.lint = lint or (lambda files: ([], False))
        self.calls = []

    async def call_tool(self, name, arguments, read_timeout_seconds=None):
        self.calls.append((name, arguments))
        if name == "read_code":
            lines = self.files[arguments["file"]].splitlines(keepends=True)
            start, end = arguments["start_line"], arguments["end_line"]
            data = {"file": arguments["file"], "start_line": start, "end_line": end, "total_lines": len(lines),
                    "content": "".join(lines[start - 1:end]), "truncated": False}
        else:
            issues, truncated = (self.security if name == "run_security_scan" else self.lint)(arguments["files"])
            data = {"issues": issues, "errors": [], "truncated": truncated}
        return SimpleNamespace(is_error=False, structured_content=data, content=[])

    def sizes(self, tool):
        return [len(args["files"]) for name, args in self.calls if name == tool]


def many_files(n):
    return [f"m{i:03}.py" for i in range(n)]


@pytest.mark.anyio
async def test_files_are_sent_in_batches_of_50():
    files = many_files(120)
    fake = FakeAnalysis({f: "x = 1\n" for f in files})

    await static_scan(state_for(files, {f: [1] for f in files}), fake)

    assert fake.sizes("run_security_scan") == [50, 50, 20]
    assert fake.sizes("run_lint") == [50, 50, 20]
    assert [f for _, args in fake.calls if _ == "run_lint" for f in args["files"]] == files  # each once, in order


@pytest.mark.anyio
async def test_cut_batch_is_scanned_again_one_file_at_a_time(caplog):
    files = ["a.py", "b.py", "c.py"]

    def security(scanned):
        if len(scanned) > 1:  # the batch is cut: c.py's issue did not fit
            return [bandit_issue("a.py", 1)], True
        return ([bandit_issue(scanned[0], 1)] if scanned[0] != "b.py" else []), False

    fake = FakeAnalysis({f: "x = 1\n" for f in files}, security=security)

    findings = (await static_scan(state_for(files, {f: [1] for f in files}), fake))["static_findings"]

    assert fake.sizes("run_security_scan") == [3, 1, 1, 1]
    assert [f.file for f in findings] == ["a.py", "c.py"]  # a.py not doubled, c.py no longer missing
    assert not any("cut" in m for m in caplog.messages)


@pytest.mark.anyio
async def test_one_file_still_cut_keeps_its_issues_with_a_warning(caplog):
    caplog.set_level(logging.WARNING, logger="reviewer.nodes.static_scan")
    fake = FakeAnalysis({"big.py": "x = 1\n" * 50},
                        lint=lambda scanned: ([ruff_issue("big.py", n) for n in range(1, 41)], True))

    findings = (await static_scan(state_for(["big.py"], {"big.py": list(range(1, 51))}), fake))["static_findings"]

    assert len(findings) == 40
    assert fake.sizes("run_lint") == [1]
    assert "run_lint cut its results for big.py; some issues may be missing" in caplog.messages


@pytest.mark.anyio
@pytest.mark.parametrize("bandit, ours", [("high", "high"), ("medium", "medium"), ("low", "low"),
                                          ("undefined", "low")])
async def test_bandit_severity(bandit, ours):
    fake = FakeAnalysis({"a.py": "x = 1\n"}, security=lambda s: ([bandit_issue("a.py", 1, severity=bandit)], False))

    (finding,) = (await static_scan(state_for(["a.py"], {"a.py": [1]}), fake))["static_findings"]

    assert finding.severity == ours


@pytest.mark.anyio
async def test_blank_reported_line_gets_the_lines_around_it():
    fake = FakeAnalysis({"a.py": "def f():\n\n    return 1\n"}, lint=lambda s: ([ruff_issue("a.py", 2)], False))

    (finding,) = (await static_scan(state_for(["a.py"], {"a.py": [2]}), fake))["static_findings"]

    assert finding.evidence == "def f():\n\n    return 1\n"


@pytest.mark.anyio
async def test_findings_are_sorted_by_file_and_line():
    fake = FakeAnalysis({"a.py": "x\n" * 9, "b.py": "x\n" * 9},
                        security=lambda s: ([bandit_issue("b.py", 2), bandit_issue("a.py", 9)], False),
                        lint=lambda s: ([ruff_issue("a.py", 3), ruff_issue("b.py", 1)], False))

    findings = (await static_scan(state_for(["a.py", "b.py"], {"a.py": [3, 9], "b.py": [1, 2]}), fake))

    assert [(f.file, f.line) for f in findings["static_findings"]] == [("a.py", 3), ("a.py", 9), ("b.py", 1),
                                                                       ("b.py", 2)]


@pytest.mark.anyio
async def test_unexpected_response_is_a_clean_error():
    class Weird(FakeAnalysis):
        async def call_tool(self, name, arguments, read_timeout_seconds=None):
            return SimpleNamespace(is_error=False, structured_content={"issues": "nope"}, content=[])

    with pytest.raises(StaticScanError, match=r"^Unexpected run_security_scan response$"):
        await static_scan(state_for(["a.py"], {"a.py": [1]}), Weird({}))


@pytest.mark.anyio
async def test_tool_error_is_passed_on():
    class Failing(FakeAnalysis):
        async def call_tool(self, name, arguments, read_timeout_seconds=None):
            return SimpleNamespace(is_error=True, structured_content=None,
                                   content=[SimpleNamespace(type="text", text="bandit timed out after 60s")])

    with pytest.raises(MCPToolError, match="run_security_scan failed: bandit timed out after 60s"):
        await static_scan(state_for(["a.py"], {"a.py": [1]}), Failing({}))


# --- test-file rule ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "test_a.py", "a_test.py", "tests/a.py", "test/a.py", "pkg/tests/sub/a.py", "Tests/A.py", "TEST_A.PY",
    "tests/conftest.py", "a.py", "pkg/a.py", "testing/a.py", "contest.py", "pkg/test_data/a.py", "attest_x.py",
    "tests/readme.txt",
])
def test_test_file_rule_matches_the_server(path):
    assert is_test_file(path) == server_is_test_file(path)
