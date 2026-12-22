"""4.5: the graph (fetch_pr -> checkout -> static_scan) and run_review, offline."""

import asyncio
import ctypes
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client

from analysis_server import server
from reviewer import graph as graph_module
from reviewer import mcp_clients
from reviewer.config import load_settings
from reviewer.graph import ReviewContext, build_graph, run_review
from reviewer.state import Finding, PRRef

FIXTURES = (Path(__file__).parent / "fixtures").resolve()
PR1 = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class RecordedGitHub:
    """Answers pull_request_read with demo PR #1's recorded responses, as JSON text like the real server."""

    def __init__(self):
        self.rec = json.loads((FIXTURES / "github" / "pr1.json").read_text(encoding="utf-8"))

    async def call_tool(self, name, arguments, read_timeout_seconds=None):
        method = arguments["method"]
        data = self.rec[method] if method != "get_files" or arguments["page"] == 1 else []
        return SimpleNamespace(is_error=False, structured_content=None,
                               content=[SimpleNamespace(type="text", text=json.dumps(data))])


@pytest.fixture
def fake_nodes(monkeypatch):
    """Replace the three node functions; record the order and what each received from the context."""
    calls = []

    async def fetch_pr(state, github):
        calls.append(("fetch_pr", github, dict(state)))
        return {"changed_files": ["a.py"], "changed_lines": {"a.py": [1]}}

    def checkout(state, workspace_dir):
        calls.append(("checkout", workspace_dir, dict(state)))
        return {"repo_dir": "r"}

    async def static_scan(state, analysis):
        calls.append(("static_scan", analysis, dict(state)))
        return {"static_findings": []}

    monkeypatch.setattr(graph_module, "fetch_pr", fetch_pr)
    monkeypatch.setattr(graph_module, "checkout", checkout)
    monkeypatch.setattr(graph_module, "static_scan", static_scan)
    return calls


@pytest.mark.anyio
async def test_nodes_run_in_order_with_their_context(fake_nodes, tmp_path):
    github, analysis = object(), object()
    context = ReviewContext(github=github, analysis=analysis, workspace_dir=tmp_path)

    final = await build_graph().ainvoke({"pr": PR1}, context=context)

    assert [(name, dep) for name, dep, _ in fake_nodes] == [
        ("fetch_pr", github), ("checkout", tmp_path), ("static_scan", analysis)]
    assert fake_nodes[1][2]["changed_files"] == ["a.py"]  # checkout sees fetch_pr's update
    assert fake_nodes[2][2]["repo_dir"] == "r"  # static_scan sees checkout's update
    assert final == {"pr": PR1, "changed_files": ["a.py"], "changed_lines": {"a.py": [1]}, "repo_dir": "r",
                     "static_findings": []}


@pytest.mark.anyio
async def test_graph_finds_demo_pr1_bug_offline(monkeypatch):
    """Real fetch_pr on recorded GitHub responses, real static_scan with the in-memory analysis server.
    Only checkout is replaced: it points at PR #1's files in tests/fixtures/demo_pr1 (no network)."""
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))
    monkeypatch.setattr(graph_module, "checkout", lambda state, workspace_dir: {"repo_dir": "demo_pr1"})

    async with Client(server.mcp) as analysis:
        context = ReviewContext(github=RecordedGitHub(), analysis=analysis, workspace_dir=FIXTURES)
        final = await build_graph().ainvoke({"pr": PR1}, context=context)

    assert final["pr_info"].head_sha.startswith("f9a83a2")
    assert final["changed_files"] == ["shop/catalog.py", "tests/test_catalog.py"]
    assert [(f.file, f.line, f.category, f.source, f.rule_id) for f in final["static_findings"]] == [
        ("shop/catalog.py", 55, "security", "bandit", "B608")]
    assert all(isinstance(f, Finding) for f in final["static_findings"])


@pytest.mark.anyio
async def test_run_review_creates_the_workspace_before_starting_servers(fake_nodes, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORKSPACE_DIR", "ws/nested")  # relative, like the default ./workspace
    settings = load_settings(env_file=None)
    started = []

    @asynccontextmanager
    async def fake_servers(settings_arg, workspace_dir):
        assert workspace_dir == tmp_path / "ws" / "nested"  # absolute, from the current folder
        assert workspace_dir.is_dir()  # already created
        started.append(workspace_dir)
        yield SimpleNamespace(github="gh", analysis="an")

    monkeypatch.setattr(graph_module, "open_servers", fake_servers)

    final = await run_review(settings, PR1)

    assert started == [tmp_path / "ws" / "nested"]
    assert [dep for _, dep, _ in fake_nodes] == ["gh", tmp_path / "ws" / "nested", "an"]
    assert final["repo_dir"] == "r"


# --- 4.6: no Python files; Ctrl+C ----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_no_python_files_stops_after_fetch_pr(fake_nodes, monkeypatch, tmp_path):
    async def fetch_pr(state, github):
        fake_nodes.append(("fetch_pr", github, dict(state)))
        return {"changed_files": [], "changed_lines": {}}

    monkeypatch.setattr(graph_module, "fetch_pr", fetch_pr)
    context = ReviewContext(github="gh", analysis="an", workspace_dir=tmp_path)

    final = await build_graph().ainvoke({"pr": PR1}, context=context)

    assert [name for name, _, _ in fake_nodes] == ["fetch_pr"]  # no checkout, no scan
    assert final == {"pr": PR1, "changed_files": [], "changed_lines": {}}


def is_running(pid: int) -> bool:
    if sys.platform == "win32":  # os.kill(pid, 0) would terminate the process on Windows
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.anyio
async def test_cancelled_review_closes_both_servers(monkeypatch, tmp_path):
    """Ctrl+C makes asyncio.run cancel the review task; here the task is cancelled directly. Two real stdio
    servers (the test helper flaky_server.py stands in for both) must be gone afterwards."""
    flaky = mcp_clients.StdioServerParameters(command=sys.executable, args=[str(FIXTURES / "flaky_server.py")])
    monkeypatch.setattr(mcp_clients, "github_server_params", lambda settings: flaky)
    monkeypatch.setattr(mcp_clients, "analysis_server_params", lambda workspace: flaky)
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    pids, started = [], asyncio.Event()

    async def fetch_pr_that_waits(state, runtime):  # replaces the graph's wrapper, so it sees both clients
        for client in (runtime.context.github, runtime.context.analysis):
            pids.append((await mcp_clients.call_tool(client, "pid", {}))["result"])
        started.set()
        await asyncio.Event().wait()  # a long review step, until cancelled

    monkeypatch.setattr(graph_module, "_fetch_pr", fetch_pr_that_waits)

    task = asyncio.create_task(run_review(load_settings(env_file=None), PR1))
    await asyncio.wait_for(started.wait(), timeout=60)
    assert len(pids) == 2 and pids[0] != pids[1] and all(is_running(pid) for pid in pids)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    deadline = time.monotonic() + 10
    while any(is_running(pid) for pid in pids) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not any(is_running(pid) for pid in pids)
