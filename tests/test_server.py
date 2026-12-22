"""Smoke tests for the MCP server (2.1, 2.2). The full MCP-level test suite comes in 2.4."""

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.types import LATEST_PROTOCOL_VERSION

from analysis_server import server
from analysis_server.analyzers import code_reader, lint

FIXTURES = (Path(__file__).parent / "fixtures").resolve()
STARTUP_TIMEOUT = 30  # seconds
TOOL_NAMES = {
    "read_code", "run_security_scan", "run_lint", "get_changed_functions", "find_callers", "find_tests_for"
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def workspace_env(monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))


def server_env(**changes) -> dict[str, str]:
    """A copy of this process's environment, with WORKSPACE_DIR / LOG_LEVEL changed or removed (None)."""
    env = {k: v for k, v in os.environ.items() if k not in ("WORKSPACE_DIR", "LOG_LEVEL")}
    env.update({k: v for k, v in changes.items() if v is not None})
    return env


@pytest.mark.anyio
async def test_lists_the_six_tools_all_read_only():
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

    assert set(tools) == TOOL_NAMES
    for t in tools.values():
        assert t.annotations.read_only_hint is True, t.name
        assert t.annotations.destructive_hint is False, t.name
        assert t.annotations.open_world_hint is False, t.name
        assert t.description, t.name
        assert t.output_schema, t.name
        assert "repo_dir" in t.input_schema["required"], t.name

    assert tools["run_lint"].input_schema["properties"]["files"]["minItems"] == 1
    lines = tools["get_changed_functions"].input_schema["properties"]["lines"]
    assert (lines["minItems"], lines["items"]["minimum"]) == (1, 1)

    tool = tools["read_code"]
    schema = tool.input_schema
    assert schema["required"] == ["repo_dir", "file"]
    assert schema["properties"]["start_line"]["minimum"] == 1
    assert set(tool.output_schema["properties"]) == {
        "file", "start_line", "end_line", "total_lines", "content", "truncated"
    }


@pytest.mark.anyio
async def test_read_code_success_and_errors(workspace_env, monkeypatch):
    async with Client(server.mcp) as client:
        ok = await client.call_tool(
            "read_code", {"repo_dir": "sample_project", "file": "pricing.py", "start_line": 6, "end_line": 8}
        )
        bad_path = await client.call_tool("read_code", {"repo_dir": "sample_project", "file": "../../conftest.py"})
        bad_arg = await client.call_tool(
            "read_code", {"repo_dir": "sample_project", "file": "pricing.py", "start_line": 0}
        )

        def crash(*args, **kwargs):
            raise RuntimeError("internal detail C:/secret/place")

        monkeypatch.setattr(code_reader, "read_code", crash)
        unexpected = await client.call_tool("read_code", {"repo_dir": "sample_project", "file": "pricing.py"})

    assert ok.is_error is False
    assert ok.structured_content["content"].startswith("def apply_discount(")
    assert (ok.structured_content["start_line"], ok.structured_content["end_line"]) == (6, 8)

    # AnalysisError -> ToolError: our safe message, no resolved path.
    assert bad_path.is_error is True
    (text,) = [c.text for c in bad_path.content]
    assert "outside the allowed folder: '../../conftest.py'" in text
    assert str(FIXTURES) not in text

    # The schema rejects start_line=0 before our code runs.
    assert bad_arg.is_error is True

    # Unexpected errors: only the SDK's generic message reaches the client.
    assert unexpected.is_error is True
    (text,) = [c.text for c in unexpected.content]
    assert "internal detail" not in text
    assert "secret" not in text


def stdio_exchange(calls: list[tuple[str, dict]], **env_changes) -> tuple[list[bytes], str, subprocess.Popen]:
    """Run the real server over stdio with raw JSON-RPC: initialize, then each tools/call (ids 2, 3, ...).

    Waits for each response before the next call, then closes stdin. Returns every stdout line,
    the whole stderr text and the finished process.
    """
    process = subprocess.Popen(
        [sys.executable, "-m", "analysis_server.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=server_env(WORKSPACE_DIR=str(FIXTURES), **env_changes),
    )
    lines: queue.Queue[bytes] = queue.Queue()
    reader = threading.Thread(target=lambda: [lines.put(line) for line in process.stdout], daemon=True)
    reader.start()

    def send(message: dict) -> None:
        process.stdin.write((json.dumps(message) + "\n").encode())
        process.stdin.flush()

    received: list[bytes] = []
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}})
        received.append(lines.get(timeout=STARTUP_TIMEOUT))
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        for request_id, (name, arguments) in enumerate(calls, start=2):
            send({"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {
                "name": name, "arguments": arguments}})
            received.append(lines.get(timeout=STARTUP_TIMEOUT))
        process.stdin.close()
        process.wait(timeout=STARTUP_TIMEOUT)
    finally:
        if process.poll() is None:
            process.kill()
    reader.join(timeout=5)
    return received + list(lines.queue), process.stderr.read().decode(), process


def test_stdio_stdout_is_protocol_only_and_logs_go_to_stderr():
    stdout, stderr, process = stdio_exchange(
        [("read_code", {"repo_dir": "sample_project", "file": "db.py"})], LOG_LEVEL="DEBUG"
    )

    # Every stdout line is a JSON-RPC message; nothing else is ever written there.
    messages = [json.loads(line) for line in stdout]
    assert all(m["jsonrpc"] == "2.0" for m in messages)
    assert [m.get("id") for m in messages] == [1, 2]
    result = messages[1]["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["file"] == "db.py"

    # Logs are on stderr, in our format, once each.
    assert "INFO __main__: Code Analysis server starting (stdio)" in stderr
    assert stderr.count("Code Analysis server starting") == 1
    assert process.returncode == 0


def test_stdio_scanners_work_end_to_end():
    # bandit and ruff run as child processes of a real stdio server. Their output is captured
    # (capture_output=True); as a second layer, the SDK's stdio transport diverts fd 1 to stderr while it
    # runs, so even a stray write to stdout lands on stderr (checked by hand in 2.4, see PROGRESS.md).
    stdout, _stderr, process = stdio_exchange([
        ("run_security_scan", {"repo_dir": "sample_project", "files": ["db.py", "client.py"]}),
        ("run_lint", {"repo_dir": "sample_project", "files": ["client.py", "db.py"]}),
    ])

    messages = [json.loads(line) for line in stdout]
    assert all(m["jsonrpc"] == "2.0" for m in messages)
    assert [m.get("id") for m in messages] == [1, 2, 3]
    scan, lints = messages[1]["result"], messages[2]["result"]
    assert scan["isError"] is False and lints["isError"] is False
    assert {(i["file"], i["line"], i["test_id"]) for i in scan["structuredContent"]["issues"]} == {
        ("db.py", 8, "B608"), ("client.py", 10, "B113")
    }
    assert {(i["file"], i["line"], i["code"]) for i in lints["structuredContent"]["issues"]} == {
        ("client.py", 3, "F401"), ("client.py", 13, "E722")
    }
    assert process.returncode == 0


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"WORKSPACE_DIR": None}, "WORKSPACE_DIR is not set"),
        ({"WORKSPACE_DIR": "tests/fixtures"}, "WORKSPACE_DIR must be an absolute path"),
        ({"WORKSPACE_DIR": str(FIXTURES / "does-not-exist")}, "WORKSPACE_DIR is not usable"),
        ({"WORKSPACE_DIR": str(FIXTURES / "sample_project" / "db.py")}, "WORKSPACE_DIR is not usable"),
        ({"WORKSPACE_DIR": str(FIXTURES), "LOG_LEVEL": "LOUD"}, "LOG_LEVEL must be one of"),
    ],
    ids=["missing", "relative", "not-found", "a-file", "bad-log-level"],
)
def test_bad_startup_config_exits_with_code_1(changes, message):
    completed = subprocess.run(
        [sys.executable, "-m", "analysis_server.server"],
        check=False,  # the exit code is what we test
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=server_env(**changes),
        timeout=STARTUP_TIMEOUT,
    )

    assert completed.returncode == 1
    assert completed.stdout == b""  # nothing on the protocol channel
    assert message in completed.stderr.decode()


# --- 2.2: the five analyzer tools -------------------------------------------------------------------------


async def call(client: Client, name: str, arguments: dict) -> dict:
    result = await client.call_tool(name, {"repo_dir": "sample_project", **arguments})
    assert result.is_error is False, [c.text for c in result.content]
    return result.structured_content


@pytest.mark.anyio
async def test_each_new_tool_on_the_sample_project(workspace_env):
    async with Client(server.mcp) as client:
        scan = await call(client, "run_security_scan", {"files": ["db.py", "client.py"]})
        lints = await call(client, "run_lint", {"files": ["client.py", "db.py"]})
        changed = await call(client, "get_changed_functions", {"file": "pricing.py", "lines": [13, 14]})
        callers_ = await call(client, "find_callers", {"function_name": "fetch_price"})
        tested = await call(client, "find_tests_for", {"function_name": "apply_discount"})
        untested = await call(client, "find_tests_for", {"function_name": "find_user"})

    assert {(i["file"], i["line"], i["test_id"]) for i in scan["issues"]} == {
        ("db.py", 8, "B608"), ("client.py", 10, "B113")
    }
    assert {(i["file"], i["line"], i["code"]) for i in lints["issues"]} == {
        ("client.py", 3, "F401"), ("client.py", 13, "E722")
    }
    assert [(f["qualified_name"], f["changed_lines"]) for f in changed["functions"]] == [("final_price", [13, 14])]
    assert [(c["file"], c["line"], c["caller_function"]) for c in callers_["callers"]] == [
        ("pricing.py", 13, "final_price")
    ]
    assert tested["has_tests"] is True
    assert untested["has_tests"] is False


@pytest.mark.anyio
async def test_new_tools_turn_analysis_errors_into_tool_errors(workspace_env):
    async with Client(server.mcp) as client:
        not_python = await client.call_tool("run_lint", {"repo_dir": "sample_project", "files": ["README.md"]})
        bad_name = await client.call_tool("find_callers", {"repo_dir": "sample_project", "function_name": "a.b"})
        empty = await client.call_tool("run_security_scan", {"repo_dir": "sample_project", "files": []})

    assert not_python.is_error is True
    assert "Only Python (.py) files can be scanned: 'README.md'" in not_python.content[0].text
    assert bad_name.is_error is True
    assert "plain Python name" in bad_name.content[0].text
    assert empty.is_error is True  # rejected by the schema (minItems 1)


@pytest.mark.anyio
async def test_slow_tool_does_not_block_other_calls(workspace_env, monkeypatch):
    # A sync tool runs in a worker thread (MCP SDK 2.x), so a long bandit/ruff run cannot block the server.
    def slow_lint(*args, **kwargs):
        time.sleep(2)
        raise RuntimeError("never mind")

    monkeypatch.setattr(lint, "run_lint", slow_lint)
    finished: dict[str, float] = {}
    async with Client(server.mcp) as client:
        start = time.monotonic()

        async def timed(name: str, arguments: dict) -> None:
            await client.call_tool(name, {"repo_dir": "sample_project", **arguments})
            finished[name] = time.monotonic() - start

        async with anyio.create_task_group() as group:
            group.start_soon(timed, "run_lint", {"files": ["db.py"]})
            await anyio.sleep(0.2)
            group.start_soon(timed, "read_code", {"file": "db.py"})

    assert finished["read_code"] < 1.5
    assert finished["run_lint"] >= 2
