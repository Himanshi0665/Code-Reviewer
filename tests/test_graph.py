"""4.5: the graph (fetch_pr -> checkout -> static_scan) and run_review, offline."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client

from analysis_server import server
from reviewer import graph as graph_module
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
