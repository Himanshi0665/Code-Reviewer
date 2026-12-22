"""2.4: the gaps left by test_server.py and test_limits.py, tested through the MCP layer (in-memory Client).

Note: Client.call_tool() validates every successful result's structuredContent against the tool's
output schema (mcp 2.3.0, ClientSession.validate_tool_result), so each successful call here also
checks the output schema.
"""

import json
from pathlib import Path
from textwrap import dedent

import pytest
from mcp import Client

from analysis_server import server

FIXTURES = (Path(__file__).parent / "fixtures").resolve()

# One successful call per tool on the sample project.
SAMPLE_CALLS = {
    "read_code": {"file": "pricing.py", "start_line": 11, "end_line": 14},
    "run_security_scan": {"files": ["db.py", "client.py"]},
    "run_lint": {"files": ["client.py"]},
    "get_changed_functions": {"file": "pricing.py", "lines": [7, 13]},
    "find_callers": {"function_name": "apply_discount"},
    "find_tests_for": {"function_name": "apply_discount"},
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def sample_env(monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))


@pytest.fixture
def ws(layout, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(layout["workspace"]))
    return layout


async def call(name: str, arguments: dict):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments)


def ok(result) -> dict:
    assert result.is_error is False, [c.text for c in result.content]
    return result.structured_content


def error_text(result) -> str:
    assert result.is_error is True
    assert result.structured_content is None
    (block,) = result.content
    return block.text


# --- scanners: a broken file goes to errors, the others are still scanned -------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("tool, expected", [
    ("run_security_scan", ("good.py", 2, "B602")),
    ("run_lint", ("good.py", 2, "F821")),  # undefined name cmd
])
async def test_scanner_reports_syntax_error_file_and_scans_the_rest(ws, tool, expected):
    (ws["repo"] / "broken.py").write_text("def f(:\n    pass\n")
    (ws["repo"] / "good.py").write_text("import subprocess\nsubprocess.call(cmd, shell=True)\n")

    result = ok(await call(tool, {"repo_dir": "repo", "files": ["broken.py", "good.py"]}))

    (error,) = result["errors"]
    assert error["file"] == "broken.py"
    found = {(i["file"], i["line"], i.get("test_id") or i.get("code")) for i in result["issues"]}
    assert expected in found
    assert all(i["file"] == "good.py" for i in result["issues"])


# --- get_changed_functions ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_changed_functions_syntax_error_is_a_tool_error(ws):
    (ws["repo"] / "broken.py").write_text("x = 1\ndef f(:\n    pass\n")

    text = error_text(await call("get_changed_functions", {"repo_dir": "repo", "file": "broken.py", "lines": [1]}))

    assert text.startswith("Error executing tool get_changed_functions: Syntax error in 'broken.py' at line 2")


@pytest.mark.anyio
async def test_changed_functions_nested_method_and_async_fields(ws):
    source = dedent(
        """\
        class Cart:
            def total(self):
                return 1

            async def refresh(self):
                def helper():
                    return 2
                return helper()
        """
    )
    (ws["repo"] / "cart.py").write_text(source)

    result = ok(await call("get_changed_functions", {"repo_dir": "repo", "file": "cart.py", "lines": [1, 3, 5, 7]}))

    found = [(f["qualified_name"], f["name"], f["kind"], f["is_async"], f["changed_lines"]) for f in result["functions"]]
    assert found == [
        ("Cart.total", "total", "method", False, [3]),
        ("Cart.refresh", "refresh", "method", True, [5]),
        ("Cart.refresh.helper", "helper", "function", False, [7]),
    ]
    assert result["lines_outside_functions"] == [1]


# --- find_callers -----------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_find_callers_no_callers_is_not_an_error(sample_env):
    result = ok(await call("find_callers", {"repo_dir": "sample_project", "function_name": "find_user"}))

    assert result["callers"] == []
    assert (result["files_scanned"], result["truncated"]) == (4, False)


@pytest.mark.anyio
async def test_find_callers_method_call_is_attribute(ws):
    (ws["repo"] / "use.py").write_text("def run(cart):\n    return cart.target()\n")

    result = ok(await call("find_callers", {"repo_dir": "repo", "function_name": "target"}))

    (only,) = result["callers"]
    assert (only["file"], only["line"], only["call_type"], only["caller_function"]) == ("use.py", 2, "attribute", "run")


# --- protocol: text content matches structured content, unknown tool, missing argument ------------------


@pytest.mark.anyio
@pytest.mark.parametrize("tool", SAMPLE_CALLS)
async def test_text_content_matches_structured_content(sample_env, tool):
    # Clients that only read the text block must get exactly the same data.
    result = await call(tool, {"repo_dir": "sample_project", **SAMPLE_CALLS[tool]})

    structured = ok(result)
    (block,) = result.content
    assert block.type == "text"
    assert json.loads(block.text) == structured


@pytest.mark.anyio
async def test_sample_calls_cover_every_tool():
    async with Client(server.mcp) as client:
        listed = {t.name for t in (await client.list_tools()).tools}

    assert set(SAMPLE_CALLS) == listed


@pytest.mark.anyio
async def test_unknown_tool_is_a_clean_error(sample_env):
    text = error_text(await call("delete_repo", {"repo_dir": "sample_project"}))

    assert text == "Unknown tool: delete_repo"


@pytest.mark.anyio
async def test_missing_required_argument_is_a_clean_error(sample_env):
    text = error_text(await call("read_code", {"repo_dir": "sample_project"}))

    assert text.startswith("Error executing tool read_code: 1 validation error")
    assert "file\n  Field required" in text
