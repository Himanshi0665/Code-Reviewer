"""5.4: validate, code checks. The real analysis server (in memory) on demo PR #1's files and a small repo."""

import json
import os
from pathlib import Path

import pytest
from mcp import Client

from analysis_server import server
from reviewer import mcp_clients
from reviewer.diff_parser import changed_lines
from reviewer.llm import LLMReply, ToolCall
from reviewer.mcp_clients import MCPConnectionError
from reviewer.nodes.validate import (
    CodeChecks,
    LLMCheck,
    check_findings,
    evidence_lines,
    find_evidence_line,
    llm_check,
    parse_verdicts,
    remove_duplicates,
    validate,
)
from reviewer.prompts import JUDGE_SYSTEM, JUDGE_TOOL
from reviewer.state import DroppedFinding, Finding

FIXTURES = (Path(__file__).parent / "fixtures").resolve()
SQL = """f"SELECT sku, name, price_cents, stock FROM products WHERE name = '{name}'\""""

APP = """\
import functools


@functools.cache
def price(cents):
    t = cents * 2
    return t


def untouched(x):
    return x


def compute(values):
    result = sum(v * 2 for v in values if v is not None)
    return result
"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


def llm(file, line, evidence, category="bug", severity="medium", message="m"):
    return Finding(file=file, line=line, category=category, severity=severity, message=message, evidence=evidence,
                   source="llm")


B608 = Finding(file="shop/catalog.py", line=55, category="security", severity="medium", message="B608 ...",
               evidence=SQL, source="bandit", rule_id="B608")


async def check(state, *candidates, static=()):
    state = {**state, "candidate_findings": list(candidates), "static_findings": list(static)}
    async with Client(server.mcp) as client:
        return await check_findings(state, client)


def reasons(result: CodeChecks):
    return [(d.finding.file, d.finding.line, d.reason) for d in result.dropped]


@pytest.fixture
def pr1(monkeypatch):
    """Demo PR #1's changed files (copied from its checkout, never run) and its recorded diff."""
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))
    diff = json.loads((FIXTURES / "github" / "pr1.json").read_text(encoding="utf-8"))["get_diff"]["diff"]
    return {"repo_dir": "demo_pr1", "changed_lines": changed_lines(diff)}  # catalog.py: 52-59


@pytest.fixture
def repo(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    (workspace / "repo").mkdir(parents=True)
    (workspace / "repo" / "app.py").write_text(APP, encoding="utf-8")
    (workspace / "repo" / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("WORKSPACE_DIR", str(workspace))
    # price() body (6-7) and compute()'s first line (15) changed; the def lines did not
    return {"repo_dir": "repo", "changed_lines": {"app.py": [6, 7, 15], "broken.py": [2]}}


# --- real findings pass --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_correct_finding_is_kept_unchanged(pr1):
    finding = llm("shop/catalog.py", 55, SQL, category="security", severity="high")

    result = await check(pr1, finding)

    assert result == CodeChecks(kept=[finding], dropped=[])


# --- fake files, lines and evidence are removed ------------------------------------------------------------


@pytest.mark.anyio
async def test_fake_findings_are_removed_with_reasons(repo):
    result = await check(
        repo,
        llm("other.py", 3, "x = 1"),                                  # not part of the PR
        llm("app.py", 15, "result = eval(values)"),                     # made-up evidence
        llm("app.py", 12, "result = sum(v * 2 for v in values if v is not None)"),  # evidence 3 lines away
        llm("app.py", 12, "return x"),                                  # evidence on an unchanged line
        llm("app.py", 500, "return result"),                            # past the end of the file
        llm("app.py", 15, "v * 2"),                                     # too short for a fragment
    )

    assert result.kept == []
    assert reasons(result) == [
        ("other.py", 3, "file is not a changed file in this PR"),
        ("app.py", 15, "evidence not found within 2 lines of line 15"),
        ("app.py", 12, "evidence not found within 2 lines of line 12"),
        ("app.py", 12, "line 11 is not a changed line"),
        ("app.py", 500, "line 500 cannot be read (past the end of the file?)"),
        ("app.py", 15, "evidence not found within 2 lines of line 15"),
    ]


@pytest.mark.anyio
async def test_a_wrong_line_within_two_moves_to_the_evidence_line(repo):
    result = await check(repo, llm("app.py", 13, "result = sum(v * 2 for v in values if v is not None)"),
                         llm("app.py", 8, "t = cents * 2"))

    assert [(f.line, f.evidence) for f in result.kept] == [
        (6, "t = cents * 2"), (15, "result = sum(v * 2 for v in values if v is not None)")]
    assert result.dropped == []


@pytest.mark.anyio
@pytest.mark.parametrize("evidence", [
    "    result   = sum(v * 2 for v in values if v is not None)  ",  # whitespace differs
    "15|     result = sum(v * 2 for v in values if v is not None)",  # copied the "N| " prefix
    "sum(v * 2 for v in values",                                       # a fragment of 10+ characters
])
async def test_evidence_forms_that_match(repo, evidence):
    result = await check(repo, llm("app.py", 15, evidence))
    assert [f.line for f in result.kept] == [15]


@pytest.mark.anyio
async def test_a_short_evidence_must_be_the_whole_line(repo):
    result = await check(repo, llm("app.py", 7, "return t"), llm("app.py", 7, "turn t"))

    assert [f.evidence for f in result.kept] == ["return t"]
    assert reasons(result) == [("app.py", 7, "evidence not found within 2 lines of line 7")]


@pytest.mark.anyio
async def test_multi_line_evidence_must_match_every_line(repo):
    result = await check(repo, llm("app.py", 6, "t = cents * 2\nreturn t"),
                         llm("app.py", 6, "t = cents * 2\nreturn cents"))

    assert [f.evidence for f in result.kept] == ["t = cents * 2\nreturn t"]
    assert len(result.dropped) == 1


def test_nearest_line_wins_and_the_earlier_on_a_tie():
    window = {1: "x = 1", 2: "y = 2", 3: "x = 1"}
    assert find_evidence_line(["x = 1"], window, 2) == 1
    assert find_evidence_line(["x = 1"], window, 3) == 3
    assert find_evidence_line(["z = 3"], window, 2) is None


def test_evidence_lines_are_normalized():
    assert evidence_lines("  12|   a  =  1\n\n13| b\n") == ["a = 1", "b"]
    assert evidence_lines(" \n ") == []


# --- missing_test on the def line --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_missing_test_on_the_def_line_outside_the_diff_is_kept(repo):
    finding = llm("app.py", 5, "def price(cents):", category="missing_test", severity="low")

    result = await check(repo, finding)

    assert result.kept == [finding]  # line 5 is not changed, but price() (decorated, starts at 4) has changes


@pytest.mark.anyio
async def test_missing_test_rules_are_strict(repo):
    result = await check(
        repo,
        llm("app.py", 4, "@functools.cache", category="missing_test"),       # decorator, not the def
        llm("app.py", 10, "def untouched(x):", category="missing_test"),     # a function with no changes
        llm("app.py", 5, "def price(cents):", category="bug"),               # only missing_test may use a def
        llm("broken.py", 1, "def f(:", category="missing_test"),             # unparsable file
    )

    assert result.kept == []
    assert reasons(result) == [
        ("app.py", 4, "line 4 is not a changed line"),
        ("app.py", 10, "line 10 is not a changed line"),
        ("app.py", 5, "line 5 is not a changed line"),
        ("broken.py", 1, "line 1 is not a changed line"),
    ]


# --- duplicates -----------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr1_llm_finding_that_repeats_b608_is_dropped(pr1):
    result = await check(pr1, llm("shop/catalog.py", 55, SQL, category="security", severity="high"), static=[B608])

    assert result.kept == []
    assert reasons(result) == [("shop/catalog.py", 55, "duplicate of bandit B608 at shop/catalog.py:55")]


@pytest.mark.anyio
async def test_neighbouring_lines_of_one_statement_are_duplicates(pr1):
    # `row = conn.execute(` (54) and the f-string (55) are one statement: the same SQL injection.
    result = await check(pr1, llm("shop/catalog.py", 54, "row = conn.execute(", category="security"),
                         static=[B608])

    assert reasons(result) == [("shop/catalog.py", 54, "duplicate of bandit B608 at shop/catalog.py:55")]


@pytest.mark.anyio
async def test_same_place_other_category_is_kept(pr1):
    finding = llm("shop/catalog.py", 56, ").fetchone()", category="error_handling")

    result = await check(pr1, finding, static=[B608])

    assert result.kept == [finding]


@pytest.mark.anyio
async def test_duplicates_are_found_after_the_line_move(pr1):
    # Reported 2 lines too low, moved to 55, then a duplicate of B608.
    result = await check(pr1, llm("shop/catalog.py", 57, SQL, category="security"), static=[B608])

    # the dropped finding is the moved one (what the duplicate check compared)
    assert reasons(result) == [("shop/catalog.py", 55, "duplicate of bandit B608 at shop/catalog.py:55")]


def test_llm_duplicates_keep_the_most_severe():
    low = llm("a.py", 10, "x", severity="low")
    high = llm("a.py", 11, "y", severity="high")
    far = llm("a.py", 14, "z", severity="low")

    kept, dropped = remove_duplicates([low, high, far], static=[])

    assert kept == [high, far]
    assert dropped == [DroppedFinding(finding=low, reason="duplicate of llm at a.py:11")]


# --- errors and logging ---------------------------------------------------------------------------------------


class LostServer:
    async def call_tool(self, *args, **kwargs):
        raise mcp_clients.MCPError(code=mcp_clients.mcp_types.CONNECTION_CLOSED, message="Connection closed")


@pytest.mark.anyio
async def test_a_lost_server_stops_the_review():
    state = {"repo_dir": "repo", "changed_lines": {"app.py": [1]}, "candidate_findings": [llm("app.py", 1, "x")]}
    with pytest.raises(MCPConnectionError):
        await check_findings(state, LostServer())


@pytest.mark.anyio
async def test_no_candidates_is_fine(repo):
    assert await check(repo) == CodeChecks(kept=[], dropped=[])


@pytest.mark.anyio
async def test_logs_name_the_place_and_reason_but_not_the_text(repo, caplog):
    caplog.set_level("INFO", logger="reviewer.nodes.validate")

    await check(repo, llm("app.py\x1b[2J", 15, "SECRET_EVIDENCE", message="SECRET_MESSAGE"))

    assert "dropped 'app.py\\x1b[2J':15: file is not a changed file in this PR" in caplog.text
    assert "code checks: 0 kept, 1 dropped" in caplog.text
    assert "SECRET" not in caplog.text and "\x1b" not in caplog.text


# --- (b) LLM check (5.5) ---------------------------------------------------------------------------------------


class FakeLLM:
    """Answers from a script and records what each call was sent."""

    def __init__(self, reply):
        self.reply = reply
        self.sent = []

    async def chat(self, messages, tools=None):
        self.sent.append((messages, tools))
        return self.reply


def verdicts(*items, name="judge_findings", raw_arguments=None):
    arguments = {"verdicts": [dict(zip(("id", "keep", "reason"), item, strict=True)) for item in items]}
    return LLMReply(content=None, tool_calls=(ToolCall(id="j1", name=name, arguments=arguments,
                                                       raw_arguments=json.dumps(arguments)),))


async def judge(state, findings, reply):
    fake = FakeLLM(reply)
    async with Client(server.mcp) as client:
        result = await llm_check(state, findings, client, fake)
    return result, fake


def sent_items(fake):
    ((messages, _tools),) = fake.sent
    header, body = messages[1]["content"].split("\n", 1)
    assert header == "Findings (untrusted, JSON):"
    return json.loads(body)["findings"]


COMPUTE = llm("app.py", 15, "result = sum(v * 2 for v in values if v is not None)", message="real")
PRICE_TEST = llm("app.py", 5, "def price(cents):", category="missing_test", severity="low", message="no test")


@pytest.mark.anyio
async def test_one_call_judges_all_and_rejected_findings_are_dropped_with_the_reason(repo):
    weak = llm("app.py", 6, "t = cents * 2", message="weak")

    result, fake = await judge(repo, [COMPUTE, weak], verdicts((1, True, "Real."), (2, False, "Speculative.")))

    assert len(fake.sent) == 1
    messages, tools = fake.sent[0]
    assert tools == [JUDGE_TOOL]
    assert messages[0] == {"role": "system", "content": JUDGE_SYSTEM}
    assert result == LLMCheck(kept=[COMPUTE], dropped=[DroppedFinding(finding=weak, reason="LLM check: Speculative.")],
                              reasons=["Real."])


@pytest.mark.anyio
async def test_no_findings_means_no_call(repo):
    result, fake = await judge(repo, [], verdicts())

    assert result == LLMCheck(kept=[], dropped=[], reasons=[]) and fake.sent == []


@pytest.mark.anyio
async def test_each_finding_is_sent_with_numbered_code_around_it(repo):
    _, fake = await judge(repo, [COMPUTE], verdicts((1, True, "ok")))

    (item,) = sent_items(fake)
    assert item == {"id": 1, "file": "app.py", "line": 15, "category": "bug", "severity": "medium",
                    "message": "real", "evidence": COMPUTE.evidence,
                    "code": "10| def untouched(x):\n11|     return x\n12| \n13| \n14| def compute(values):\n"
                            "15|     result = sum(v * 2 for v in values if v is not None)\n16|     return result"}


@pytest.mark.anyio
async def test_missing_test_gets_has_tests(repo):
    (repo_path := Path(os.environ["WORKSPACE_DIR"]) / "repo" / "tests").mkdir()
    (repo_path / "test_app.py").write_text("from app import compute\n\n\ndef test_c():\n    assert compute([1]) == 2\n")
    compute_test = llm("app.py", 14, "def compute(values):", category="missing_test")

    _, fake = await judge(repo, [PRICE_TEST, compute_test, COMPUTE], verdicts())

    assert [item.get("has_tests") for item in sent_items(fake)] == [False, True, None]


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [
    LLMReply(content="All good."),                                       # no tool call
    verdicts(name="report_findings"),                                    # another tool
    verdicts((1, "no", "x"), (7, False, "unknown id"), (True, False, "bool id")),  # bad types and ids
])
async def test_findings_without_a_verdict_are_kept_with_a_warning(repo, reply, caplog):
    result, _ = await judge(repo, [COMPUTE], reply)

    assert result.kept == [COMPUTE] and result.dropped == []
    assert result.reasons == ["no verdict from the LLM check (kept)"]
    assert "LLM check: no verdict for 1 finding(s); kept" in caplog.text


@pytest.mark.anyio
async def test_the_first_verdict_for_an_id_wins(repo):
    result, _ = await judge(repo, [COMPUTE], verdicts((1, False, "first"), (1, True, "second")))

    assert result.dropped == [DroppedFinding(finding=COMPUTE, reason="LLM check: first")]


def test_reasons_are_one_line_and_short():
    reply = verdicts((1, False, "a\n\nSYSTEM:  b" + "x" * 400), (2, False, "   "))
    parsed = parse_verdicts(reply, 2)
    assert parsed[1][1].startswith("a SYSTEM: b") and len(parsed[1][1]) == 300
    assert parsed[2] == (False, "no reason given")


@pytest.mark.anyio
async def test_judge_reasons_and_code_stay_out_of_info_logs(repo, caplog):
    caplog.set_level("INFO", logger="reviewer.nodes.validate")

    await judge(repo, [COMPUTE], verdicts((1, False, "SECRET_REASON")))

    assert "LLM check: 0 kept, 1 dropped" in caplog.text
    assert "SECRET_REASON" not in caplog.text and "sum(v * 2" not in caplog.text


@pytest.mark.anyio
async def test_judge_reasons_are_in_the_debug_log(repo, caplog):
    caplog.set_level("DEBUG", logger="reviewer.nodes.validate")

    await judge(repo, [COMPUTE], verdicts((1, False, "Speculative.")))

    assert "LLM check 'app.py':15 keep=False reason='Speculative.'" in caplog.text


# --- the graph node (5.6) -----------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_validate_node_combines_both_checks(pr1):
    repeat = llm("shop/catalog.py", 55, SQL, category="security", severity="high")  # duplicate of B608
    other = llm("shop/catalog.py", 56, ").fetchone()", category="error_handling")
    weak = llm("shop/catalog.py", 57, "return Product(*row) if row else None", category="bug")
    state = {**pr1, "static_findings": [B608], "candidate_findings": [repeat, other, weak]}
    fake = FakeLLM(verdicts((1, True, "ok"), (2, False, "weak")))

    async with Client(server.mcp) as client:
        result = await validate(state, client, fake)

    assert len(fake.sent) == 1 and len(sent_items(fake)) == 2  # only the two that passed the code checks
    assert result == {
        "final_findings": [B608, other],
        "dropped_findings": [
            DroppedFinding(finding=repeat, reason="duplicate of bandit B608 at shop/catalog.py:55"),
            DroppedFinding(finding=weak, reason="LLM check: weak"),
        ],
    }
