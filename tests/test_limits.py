"""2.3: errors and limits, tested through the MCP layer (in-memory Client).

Covers the Done-when: clean errors for bad paths, missing files, tool timeouts and huge outputs.
"""

import json
import subprocess

import pytest
from mcp import Client

from analysis_server import server
from analysis_server.analyzers import callers, functions, lint, security, tests_finder

# Valid arguments for each tool (besides repo_dir), using the `layout` fixture's repo/app.py.
TOOL_ARGS = {
    "read_code": {"file": "app.py"},
    "run_security_scan": {"files": ["app.py"]},
    "run_lint": {"files": ["app.py"]},
    "get_changed_functions": {"file": "app.py", "lines": [1]},
    "find_callers": {"function_name": "target"},
    "find_tests_for": {"function_name": "target"},
}
FILE_TOOLS = {"read_code": "file", "get_changed_functions": "file", "run_security_scan": "files", "run_lint": "files"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def ws(layout, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(layout["workspace"]))
    return layout


async def call(name: str, arguments: dict):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments)


def error_text(result) -> str:
    """Every failure has the same shape: is_error, one text block, no structured content, no traceback."""
    assert result.is_error is True
    assert result.structured_content is None
    (block,) = result.content
    assert block.type == "text"
    assert "Traceback" not in block.text
    assert 'File "' not in block.text  # no traceback frames
    return block.text


def ok(result) -> dict:
    assert result.is_error is False, [c.text for c in result.content]
    return result.structured_content


def with_file(name: str, relative: str) -> dict:
    """TOOL_ARGS for `name`, with its file argument replaced."""
    args = dict(TOOL_ARGS[name])
    args[FILE_TOOLS[name]] = [relative] if FILE_TOOLS[name] == "files" else relative
    return args


# --- bad paths (all 6 tools) ------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("tool", TOOL_ARGS)
@pytest.mark.parametrize("repo_dir", ["../outside", "..", "", ".git"])
async def test_bad_repo_dir_gives_clean_error(ws, tool, repo_dir):
    text = error_text(await call(tool, {"repo_dir": repo_dir, **TOOL_ARGS[tool]}))

    assert text.startswith(f"Error executing tool {tool}: ")
    assert str(ws["outside"]) not in text and str(ws["workspace"]) not in text  # no resolved paths


@pytest.mark.anyio
@pytest.mark.parametrize("tool", TOOL_ARGS)
async def test_absolute_repo_dir_is_rejected(ws, tool):
    text = error_text(await call(tool, {"repo_dir": str(ws["outside"]), **TOOL_ARGS[tool]}))

    assert "must be a relative path" in text


@pytest.mark.anyio
@pytest.mark.parametrize("tool", TOOL_ARGS)
async def test_repo_dir_symlink_outside_is_rejected(ws, tool, make_symlink):
    make_symlink(ws["workspace"] / "linked", ws["outside"])

    text = error_text(await call(tool, {"repo_dir": "linked", **TOOL_ARGS[tool]}))

    assert "outside the allowed folder: 'linked'" in text
    assert str(ws["outside"]) not in text


@pytest.mark.anyio
@pytest.mark.parametrize("tool", FILE_TOOLS)
async def test_file_outside_repo_is_rejected(ws, tool):
    (ws["outside"] / "x.py").write_text("x = 1\n")

    text = error_text(await call(tool, {"repo_dir": "repo", **with_file(tool, "../../outside/x.py")}))

    assert "outside the allowed folder: '../../outside/x.py'" in text
    assert str(ws["outside"]) not in text


# --- missing files and folders ------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("tool", FILE_TOOLS)
async def test_missing_file(ws, tool):
    text = error_text(await call(tool, {"repo_dir": "repo", **with_file(tool, "nope.py")}))

    assert "File not found: 'nope.py'" in text


@pytest.mark.anyio
@pytest.mark.parametrize("tool", TOOL_ARGS)
async def test_missing_repo_dir(ws, tool):
    text = error_text(await call(tool, {"repo_dir": "no-such-repo", **TOOL_ARGS[tool]}))

    assert "not found: 'no-such-repo'" in text


# --- timeouts --------------------------------------------------------------------------------------------


def timeout_run(*args, **kwargs):
    raise subprocess.TimeoutExpired(cmd="scanner", timeout=60)


@pytest.mark.anyio
@pytest.mark.parametrize("tool, module, tool_name", [
    ("run_security_scan", security, "bandit"),
    ("run_lint", lint, "ruff"),
])
async def test_scanner_timeout(ws, monkeypatch, tool, module, tool_name):
    monkeypatch.setattr(module.subprocess, "run", timeout_run)

    text = error_text(await call(tool, {"repo_dir": "repo", **TOOL_ARGS[tool]}))

    assert text == f"Error executing tool {tool}: {tool_name} timed out after 60s"


class JumpingClock:
    """time.monotonic() that jumps 100 s on every call, so the walk's deadline passes at once."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        self.now += 100
        return self.now


@pytest.mark.anyio
@pytest.mark.parametrize("tool, module", [("find_callers", callers), ("find_tests_for", tests_finder)])
async def test_repo_walk_timeout(ws, monkeypatch, tool, module):
    monkeypatch.setattr(module, "time", JumpingClock())  # only this module's clock; anyio keeps the real one

    text = error_text(await call(tool, {"repo_dir": "repo", **TOOL_ARGS[tool]}))

    assert f"{tool} stopped after 30s" in text
    assert "too large to search in time" in text


# --- huge outputs: size guard -------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_read_code_huge_output_is_refused(ws):
    (ws["repo"] / "wide.py").write_text("".join(f"x{n} = '{'a' * 300}'\n" for n in range(200)))

    text = error_text(await call("read_code", {"repo_dir": "repo", "file": "wide.py"}))

    assert "Result is too large (" in text
    assert f"limit {server.MAX_OUTPUT_CHARS}); ask for a smaller line range" in text
    # A smaller range of the same file still works.
    part = ok(await call("read_code", {"repo_dir": "repo", "file": "wide.py", "start_line": 1, "end_line": 50}))
    assert part["end_line"] == 50


@pytest.mark.anyio
async def test_normal_200_line_read_fits(ws):
    (ws["repo"] / "normal.py").write_text("".join(f"value_{n} = compute(alpha, beta, gamma)  # {'c' * 60}\n" for n in range(300)))

    result = ok(await call("read_code", {"repo_dir": "repo", "file": "normal.py"}))

    assert (result["end_line"], result["truncated"]) == (200, True)  # the 200-line limit, not the size guard


# --- huge outputs: result counts -----------------------------------------------------------------------------


def long_line_scan_file() -> str:
    """The worst case measured in 2.3: 120-character lines, each with a bandit and a ruff finding."""
    lines = ["import subprocess"]
    for n in range(150):
        sql = f"q{n} = \"SELECT * FROM users WHERE name = '\" + name + \"' AND city = '\" + city + \"' ORDER BY id\"  # "
        lines.append(sql + "x" * (120 - len(sql)))
        call_ = f"subprocess.call(cmd{n}, shell=True)  # "
        lines.append(call_ + "x" * (120 - len(call_)))
    return "\n".join(lines) + "\n"


@pytest.mark.anyio
async def test_worst_case_security_scan_fits_after_the_cut(ws):
    (ws["repo"] / "big.py").write_text(long_line_scan_file())

    result = ok(await call("run_security_scan", {"repo_dir": "repo", "files": ["big.py"]}))

    assert len(result["issues"]) == server.MAX_SECURITY_ISSUES == 40
    assert result["truncated"] is True
    assert len(json.dumps(result)) <= server.MAX_OUTPUT_CHARS


@pytest.mark.anyio
async def test_worst_case_lint_fits_after_the_cut(ws):
    (ws["repo"] / "big.py").write_text(long_line_scan_file())

    result = ok(await call("run_lint", {"repo_dir": "repo", "files": ["big.py"]}))

    assert len(result["issues"]) == server.MAX_RESULTS == 100
    assert result["truncated"] is True
    assert len(json.dumps(result)) <= server.MAX_OUTPUT_CHARS


@pytest.mark.anyio
async def test_high_severity_issue_is_kept_when_low_ones_are_dropped(ws):
    # 60 LOW-severity asserts (B101) first, one HIGH-severity shell=True call (B602) on the LAST line.
    source = "import subprocess\n" + "".join(f"assert value_{n}\n" for n in range(60)) + "subprocess.call(cmd, shell=True)\n"
    (ws["repo"] / "mixed.py").write_text(source)

    result = ok(await call("run_security_scan", {"repo_dir": "repo", "files": ["mixed.py"]}))

    assert result["truncated"] is True
    assert len(result["issues"]) == 40
    first = result["issues"][0]
    assert (first["test_id"], first["severity"], first["line"]) == ("B602", "high", 62)
    severities = [i["severity"] for i in result["issues"]]
    assert severities == sorted(severities, key=server.LEVEL_RANK.__getitem__)


@pytest.mark.anyio
async def test_scan_not_cut_when_under_the_limit(ws):
    result = ok(await call("run_security_scan", {"repo_dir": "repo", "files": ["app.py"]}))

    assert result["truncated"] is False


@pytest.mark.anyio
async def test_many_callers_are_cut(ws):
    (ws["repo"] / "calls.py").write_text("".join("target()\n" for _ in range(150)))

    result = ok(await call("find_callers", {"repo_dir": "repo", "function_name": "target"}))

    assert len(result["callers"]) == 100
    assert result["callers"][-1]["line"] == 100  # the first 100, in file/line order
    assert result["truncated"] is True


@pytest.mark.anyio
async def test_has_tests_is_decided_before_the_cut(ws):
    # 150 import-only references, then one real call on the last line: the call is cut, has_tests stays true.
    source = "".join("from app import target\n" for _ in range(150)) + "def test_it():\n    target()\n"
    (ws["repo"] / "test_many.py").write_text(source)

    result = ok(await call("find_tests_for", {"repo_dir": "repo", "function_name": "target"}))

    assert len(result["references"]) == 100
    assert {r["kind"] for r in result["references"]} == {"import"}
    assert result["has_tests"] is True
    assert result["truncated"] is True


@pytest.mark.anyio
async def test_many_file_errors_are_cut(ws):
    for n in range(120):
        (ws["repo"] / f"broken_{n:03}.py").write_text("def f(:\n")

    result = ok(await call("find_callers", {"repo_dir": "repo", "function_name": "target"}))

    assert len(result["errors"]) == 100
    assert result["truncated"] is True


# --- input limits (schema, before any tool code runs) ----------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("tool, arguments", [
    ("run_lint", {"files": [f"f{n}.py" for n in range(51)]}),
    ("run_security_scan", {"files": ["x" * 1001 + ".py"]}),
    ("get_changed_functions", {"file": "app.py", "lines": list(range(1, 2002))}),
    ("find_callers", {"function_name": "f" * 201}),
    ("read_code", {"file": "a/" * 600}),
], ids=["51-files", "long-file-name", "2001-lines", "long-function-name", "long-path"])
async def test_input_limits(ws, monkeypatch, tool, arguments):
    for module, name in [(lint, "run_lint"), (security, "run_security_scan"), (functions, "get_changed_functions"),
                         (callers, "find_callers")]:
        monkeypatch.setattr(module, name, lambda *a, **k: pytest.fail("the analyzer must not run"))

    text = error_text(await call(tool, {"repo_dir": "repo", **arguments}))

    assert "validation error" in text


@pytest.mark.anyio
async def test_inputs_at_the_limits_are_accepted(ws):
    (ws["repo"] / "long.py").write_text("x = 1\n" * 2000)

    result = ok(await call("get_changed_functions", {"repo_dir": "repo", "file": "long.py", "lines": list(range(1, 2001))}))

    assert len(result["lines_outside_functions"]) == 2000


# --- consistent errors: unexpected crash ----------------------------------------------------------------------


@pytest.mark.anyio
async def test_unexpected_error_is_generic(ws, monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError(f"secret detail in {ws['outside']}")

    monkeypatch.setattr(functions, "get_changed_functions", crash)

    text = error_text(await call("get_changed_functions", {"repo_dir": "repo", **TOOL_ARGS["get_changed_functions"]}))

    assert text == "Error executing tool get_changed_functions"
