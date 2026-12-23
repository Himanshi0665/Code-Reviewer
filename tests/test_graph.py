"""4.5/5.6/6.1: the graph (fetch_pr -> ... -> validate -> human_approval -> publish) and run_review, offline."""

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
from langgraph.types import Command
from mcp import Client
from pydantic import SecretStr

from analysis_server import server
from reviewer import graph as graph_module
from reviewer import mcp_clients
from reviewer.config import load_settings
from reviewer.graph import ReviewContext, build_graph, new_checkpointer, run_review
from reviewer.llm import LLMReply, ToolCall
from reviewer.nodes.approval import publish as real_publish
from reviewer.publisher import build_review
from reviewer.state import DroppedFinding, Finding, PRRef, Review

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


LLM, ROUNDS = object(), 8  # the fake nodes only pass them on


class Calls(list):
    """The recorded node calls; `findings` is what the fake validate returns."""


def context_for(github, analysis, workspace_dir, llm=LLM, dry_run=True):
    return ReviewContext(github=github, analysis=analysis, workspace_dir=workspace_dir, llm=llm, max_rounds=ROUNDS,
                         dry_run=dry_run)


def never_ask(state):
    raise AssertionError("ask must not be called")


@pytest.fixture
def fake_nodes(monkeypatch):
    """Replace the five node functions; record the order and what each received from the context."""
    calls = Calls()

    async def fetch_pr(state, github):
        calls.append(("fetch_pr", github, dict(state)))
        return {"changed_files": ["a.py"], "changed_lines": {"a.py": [1]}}

    def checkout(state, workspace_dir):
        calls.append(("checkout", workspace_dir, dict(state)))
        return {"repo_dir": "r"}

    async def static_scan(state, analysis):
        calls.append(("static_scan", analysis, dict(state)))
        return {"static_findings": []}

    async def investigate(state, analysis, llm, max_rounds):
        calls.append(("investigate", (analysis, llm, max_rounds), dict(state)))
        return {"candidate_findings": []}

    async def validate(state, analysis, llm):
        calls.append(("validate", (analysis, llm), dict(state)))
        return {"final_findings": list(calls_findings), "dropped_findings": []}

    async def publish(state, dry_run, allowed_repos, write_token):
        calls.append(("publish", dry_run, dict(state)))
        calls.publish_args = (allowed_repos, write_token)
        return {}

    calls_findings = []  # what the fake validate returns; a test may fill it
    calls.findings = calls_findings

    monkeypatch.setattr(graph_module, "fetch_pr", fetch_pr)
    monkeypatch.setattr(graph_module, "checkout", checkout)
    monkeypatch.setattr(graph_module, "static_scan", static_scan)
    monkeypatch.setattr(graph_module, "investigate", investigate)
    monkeypatch.setattr(graph_module, "validate", validate)
    monkeypatch.setattr(graph_module, "publish", publish)
    return calls


@pytest.mark.anyio
async def test_nodes_run_in_order_with_their_context(fake_nodes, tmp_path):
    github, analysis = object(), object()
    context = context_for(github, analysis, tmp_path)

    final = await build_graph().ainvoke({"pr": PR1}, context=context)

    assert [(name, dep) for name, dep, _ in fake_nodes] == [
        ("fetch_pr", github), ("checkout", tmp_path), ("static_scan", analysis),
        ("investigate", (analysis, LLM, ROUNDS)), ("validate", (analysis, LLM))]
    assert fake_nodes[1][2]["changed_files"] == ["a.py"]  # checkout sees fetch_pr's update
    assert fake_nodes[2][2]["repo_dir"] == "r"  # static_scan sees checkout's update
    assert fake_nodes[4][2]["candidate_findings"] == []  # validate sees investigate's update
    assert final == {"pr": PR1, "changed_files": ["a.py"], "changed_lines": {"a.py": [1]}, "repo_dir": "r",
                     "static_findings": [], "candidate_findings": [], "final_findings": [], "dropped_findings": []}


class ScriptedLLM:
    """Replies from a script, like the real LLM's chat(); records the tools offered on each call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.offered = []
        self.tokens = 0

    async def chat(self, messages, tools=None):
        self.offered.append([t["function"]["name"] for t in tools])
        return self.replies.pop(0)


def tool_reply(name, arguments):
    return LLMReply(content=None, tool_calls=(ToolCall(id="c1", name=name, arguments=arguments,
                                                       raw_arguments=json.dumps(arguments)),))


SQL = """f"SELECT sku, name, price_cents, stock FROM products WHERE name = '{name}'\""""


@pytest.mark.anyio
async def test_full_graph_on_demo_pr1_offline(monkeypatch):
    """Real fetch_pr on recorded GitHub responses, real static_scan, investigate and validate with the in-memory
    analysis server and a scripted LLM. Only checkout is replaced: it points at PR #1's files in
    tests/fixtures/demo_pr1 (no network). The LLM repeats B608 (as Groq did in 5.3) and reports one weak finding;
    validate drops the repeat as a duplicate, and the judge rejects the weak one."""
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))
    monkeypatch.setattr(graph_module, "checkout", lambda state, workspace_dir: {"repo_dir": "demo_pr1"})
    repeat = {"file": "shop/catalog.py", "line": 55, "category": "security", "severity": "high",
              "message": "SQL injection.", "evidence": SQL}
    weak = {"file": "shop/catalog.py", "line": 57, "category": "bug", "severity": "low",
            "message": "row may be a tuple.", "evidence": "return Product(*row) if row else None"}
    llm = ScriptedLLM(tool_reply("report_findings", {"findings": [repeat, weak]}),
                      tool_reply("judge_findings", {"verdicts": [{"id": 1, "keep": False, "reason": "Fine."}]}))

    config = {"configurable": {"thread_id": "pr1"}}
    async with Client(server.mcp) as analysis:
        context = context_for(RecordedGitHub(), analysis, FIXTURES, llm=llm)
        graph = build_graph(checkpointer=new_checkpointer())
        final = await graph.ainvoke({"pr": PR1}, config, context=context)
        assert final["__interrupt__"][0].value == {"findings": 1}  # paused for approval (6.1)
        final = await graph.ainvoke(Command(resume="rejected"), config, context=context)
    assert final["approval"] == "rejected"

    assert final["pr_info"].head_sha.startswith("f9a83a2")
    assert final["changed_files"] == ["shop/catalog.py", "tests/test_catalog.py"]
    b608 = ("shop/catalog.py", 55, "security", "bandit", "B608")
    assert [(f.file, f.line, f.category, f.source, f.rule_id) for f in final["static_findings"]] == [b608]
    assert [(f.file, f.line, f.category, f.source, f.rule_id) for f in final["final_findings"]] == [b608]
    assert all(isinstance(f, Finding) for f in final["final_findings"])
    assert [(d.finding.line, d.reason) for d in final["dropped_findings"]] == [
        (55, "duplicate of bandit B608 at shop/catalog.py:55"), (57, "LLM check: Fine.")]
    assert all(isinstance(d, DroppedFinding) for d in final["dropped_findings"])
    assert llm.offered == [["read_code", "find_callers", "find_tests_for", "report_findings"], ["judge_findings"]]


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

    final = await run_review(settings, PR1, LLM, never_ask)  # the fake validate finds nothing: no question

    assert started == [tmp_path / "ws" / "nested"]
    assert [dep for _, dep, _ in fake_nodes] == ["gh", tmp_path / "ws" / "nested", "an", ("an", LLM, 8),
                                                 ("an", LLM)]
    assert final["repo_dir"] == "r"


# --- 4.6: no Python files; Ctrl+C ----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_no_python_files_stops_after_fetch_pr(fake_nodes, monkeypatch, tmp_path):
    async def fetch_pr(state, github):
        fake_nodes.append(("fetch_pr", github, dict(state)))
        return {"changed_files": [], "changed_lines": {}}

    monkeypatch.setattr(graph_module, "fetch_pr", fetch_pr)
    context = context_for("gh", "an", tmp_path)

    final = await build_graph().ainvoke({"pr": PR1}, context=context)

    assert [name for name, _, _ in fake_nodes] == ["fetch_pr"]  # no checkout, scan, investigate or validate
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

    task = asyncio.create_task(run_review(load_settings(env_file=None), PR1, LLM, never_ask))
    await asyncio.wait_for(started.wait(), timeout=60)
    assert len(pids) == 2 and pids[0] != pids[1] and all(is_running(pid) for pid in pids)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    deadline = time.monotonic() + 10
    while any(is_running(pid) for pid in pids) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not any(is_running(pid) for pid in pids)


# --- 6.1: approval -----------------------------------------------------------------------------------------------


F1 = Finding(file="a.py", line=1, category="bug", severity="high", message="m", evidence="e", source="llm")


@pytest.fixture
def fake_servers(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))

    @asynccontextmanager
    async def servers(settings_arg, workspace_dir):
        yield SimpleNamespace(github="gh", analysis="an")

    monkeypatch.setattr(graph_module, "open_servers", servers)


@pytest.mark.anyio
@pytest.mark.parametrize("answer, published", [("approved", True), ("rejected", False)])
async def test_run_review_asks_and_publishes_only_when_approved(fake_nodes, fake_servers, answer, published):
    fake_nodes.findings.append(F1)
    seen = []

    def ask(state):
        seen.append(state)
        assert [name for name, _, _ in fake_nodes][-1] == "validate"  # paused before publish
        return answer

    final = await run_review(load_settings(env_file=None), PR1, LLM, ask)

    assert len(seen) == 1 and seen[0]["final_findings"] == [F1]
    assert isinstance(seen[0]["final_findings"][0], Finding)  # restored from the checkpoint as the real type
    assert final["approval"] == answer
    publish_calls = [c for c in fake_nodes if c[0] == "publish"]
    assert bool(publish_calls) is published
    if published:
        _, dry_run, state = publish_calls[0]
        assert dry_run is True  # from the context, passed again on resume
        assert state["final_findings"] == seen[0]["final_findings"]  # what you see is what gets posted


@pytest.mark.anyio
async def test_no_findings_skips_approval_and_publish(fake_nodes, fake_servers):
    final = await run_review(load_settings(env_file=None), PR1, LLM, never_ask)

    assert "approval" not in final
    assert [name for name, _, _ in fake_nodes] == ["fetch_pr", "checkout", "static_scan", "investigate", "validate"]


@pytest.mark.anyio
async def test_publish_dry_run_setting_reaches_the_node(fake_nodes, fake_servers, monkeypatch):
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")
    fake_nodes.findings.append(F1)

    await run_review(load_settings(env_file=None), PR1, LLM, lambda state: "approved")

    assert [dry_run for name, dry_run, _ in fake_nodes if name == "publish"] == [False]


@pytest.mark.anyio
async def test_allowed_repos_and_write_token_reach_publish(fake_nodes, fake_servers, monkeypatch):
    """6.4: publish checks ALLOWED_REPOS again and posts with GITHUB_WRITE_TOKEN, both from the settings."""
    monkeypatch.setenv("ALLOWED_REPOS", "Himanshi0665/demo-repo,a/b")
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", "github_pat_TESTONLY_graph_0123456789abcdefghij")
    fake_nodes.findings.append(F1)

    await run_review(load_settings(env_file=None), PR1, LLM, lambda state: "approved")

    allowed, token = fake_nodes.publish_args
    assert allowed == ["Himanshi0665/demo-repo", "a/b"]
    assert token.get_secret_value() == "github_pat_TESTONLY_graph_0123456789abcdefghij"


def test_context_repr_hides_the_write_token():
    context = ReviewContext(github=None, analysis=None, workspace_dir=Path("/w"), llm=None, max_rounds=1,
                            dry_run=False, write_token=SecretStr("github_pat_TESTONLY_repr_0123456789abcdefghij"))

    assert "github_pat_" not in repr(context)


@pytest.mark.anyio
async def test_each_review_gets_its_own_thread(fake_nodes, fake_servers, monkeypatch):
    threads = []
    real_build = graph_module.build_graph

    def recording_build(checkpointer=None):
        graph = real_build(checkpointer=checkpointer)
        original = graph.ainvoke

        async def ainvoke(value, config=None, **kwargs):
            threads.append(config["configurable"]["thread_id"])
            return await original(value, config, **kwargs)

        graph.ainvoke = ainvoke
        return graph

    monkeypatch.setattr(graph_module, "build_graph", recording_build)
    fake_nodes.findings.append(F1)

    await run_review(load_settings(env_file=None), PR1, LLM, lambda state: "rejected")
    await run_review(load_settings(env_file=None), PR1, LLM, lambda state: "rejected")

    assert len(threads) == 4 and threads[0] == threads[1] and threads[2] == threads[3] and threads[0] != threads[2]


# --- 6.2: edits ---------------------------------------------------------------------------------------------------

F2 = Finding(file="b.py", line=2, category="security", severity="medium", message="second", evidence="eval(s)",
             source="llm")
F3 = Finding(file="c.py", line=3, category="missing_test", severity="low", message="third", evidence="def f():",
             source="llm")


def answers(*items):
    """An ask() that gives these answers in turn and records the findings it was shown."""
    shown = []

    def ask(state):
        shown.append(list(state["final_findings"]))
        return items[len(shown) - 1]

    ask.shown = shown
    return ask


def published(fake_nodes):
    return [state["final_findings"] for name, _, state in fake_nodes if name == "publish"]


@pytest.mark.anyio
async def test_edited_findings_are_the_ones_passed_to_publish(fake_nodes, fake_servers):
    """Done when (6.2): remove one finding and edit one message, see them, then approve."""
    fake_nodes.findings.extend([F1, F2, F3])
    ask = answers({"remove": [2], "messages": [[1, "Use ast.literal_eval."]]}, "approved")

    final = await run_review(load_settings(env_file=None), PR1, LLM, ask)

    edited = [F1, F2.model_copy(update={"message": "Use ast.literal_eval."})]
    assert ask.shown == [[F1, F2, F3], edited]  # the edit is shown before the second question
    assert published(fake_nodes) == [edited]  # what you see is what gets posted
    assert final["final_findings"] == edited and final["approval"] == "approved"


@pytest.mark.anyio
async def test_real_publish_formats_the_edited_findings_in_dry_run(fake_nodes, fake_servers, monkeypatch):
    """6.3: with the real publish node, the review is built from exactly the findings shown last."""
    monkeypatch.setattr(graph_module, "publish", real_publish)
    fake_nodes.findings.extend([F1, F2])
    ask = answers({"messages": [[0, "Edited message"]]}, "approved")

    final = await run_review(load_settings(env_file=None), PR1, LLM, ask)

    shown_last = ask.shown[-1]
    assert final["review"] == build_review({"final_findings": shown_last, "changed_lines": {"a.py": [1]}})
    assert isinstance(final["review"], Review)
    assert "Edited message" in final["review"].comments[0].body  # F1 is on a changed line: inline
    assert "second" in final["review"].body  # F2 (b.py) is not: in the summary


@pytest.mark.anyio
async def test_edit_then_reject_publishes_nothing(fake_nodes, fake_servers):
    fake_nodes.findings.extend([F1, F2])

    final = await run_review(load_settings(env_file=None), PR1, LLM, answers({"remove": [0]}, "rejected"))

    assert published(fake_nodes) == [] and final["approval"] == "rejected"


@pytest.mark.anyio
async def test_removing_every_finding_ends_without_asking_again(fake_nodes, fake_servers):
    fake_nodes.findings.extend([F1, F2])
    ask = answers({"remove": [0, 1]})

    final = await run_review(load_settings(env_file=None), PR1, LLM, ask)

    assert len(ask.shown) == 1 and published(fake_nodes) == []
    assert final["final_findings"] == [] and final["approval"] is None


@pytest.mark.anyio
async def test_many_edits_in_a_row(fake_nodes, fake_servers):
    fake_nodes.findings.append(F1)
    edits = [{"messages": [[0, f"message {n}"]]} for n in range(30)]
    ask = answers(*edits, "approved")

    await run_review(load_settings(env_file=None), PR1, LLM, ask)

    assert len(ask.shown) == 31
    assert [f.message for f in published(fake_nodes)[0]] == ["message 29"]


@pytest.mark.anyio
async def test_typed_edit_end_to_end(fake_nodes, fake_servers, capsys, monkeypatch):
    """The real prompt (cli.ask_approval) with typed answers, and the real graph with fake nodes: the numbers the
    person types (in display order) reach publish as the right findings."""
    from reviewer import cli

    fake_nodes.findings.extend([F3, F2, F1])  # positions 0, 1, 2; shown as [1] high a.py, [2] b.py, [3] c.py
    typed = iter(["e", "3", "1", "Fix the bare except.", "", "y"])  # remove [3], edit [1]'s message, then yes

    def short_report(state, debug=False):  # the fake state has no PR info; show only the numbered files
        findings = state["final_findings"]
        return "\n".join(f"[{n}] {findings[i].file}" for n, i in enumerate(cli.display_order(findings), start=1))

    monkeypatch.setattr(cli, "format_report", short_report)

    await run_review(load_settings(env_file=None), PR1, LLM,
                     lambda state: cli.ask_approval(state, read=lambda prompt: next(typed)))

    out = capsys.readouterr().out
    assert out.index("[1] a.py\n[2] b.py\n[3] c.py\n") < out.index("[1] a.py\n[2] b.py\n\n")  # updated report
    (posted,) = published(fake_nodes)
    assert [(f.file, f.message) for f in posted] == [("b.py", "second"), ("a.py", "Fix the bare except.")]
