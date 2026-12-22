"""Validate: (a) code checks on the LLM's candidate findings (5.4, no LLM), and (b) one batched LLM check (5.5).

Each candidate finding must pass, in this order (the first failure is the reason it is dropped):
1. its file is one of the PR's changed .py files;
2. its evidence matches a line within +-2 of its line; the finding moves to the nearest matching line;
3. that line is a changed line, or, for missing_test only, the def line of a function that contains changed
   lines (the approved prompt asks for the def line, 5.2);
4. it is not a duplicate: same file and category, lines within +-2, of a static finding (the static one is kept)
   or of a more severe LLM finding.

Static findings are not checked here (they come from changed lines and their evidence is read from the file,
4.4); they are only used for the duplicate check.

(b) llm_check (5.5): ONE LLM call (D9) judges all LLM findings that passed (a); static findings are never judged
(approved). Each finding is sent with the code around it (+-5 numbered lines) and, for missing_test, has_tests
from find_tests_for (the judge cannot call tools). No findings, no call. A finding the model rejects is dropped
with "LLM check: <reason>", in the same dropped list as (a) (5.6 must keep that list). A finding with no verdict,
or a reply with no judge_findings call, is kept with a warning (approved). The graph node comes in 5.6.

Dropped findings are returned with a reason and logged as file:line + reason only (never message or evidence).
The file name comes from the model, so it is logged with %r. The judge's reasons can quote code, so they are
logged only at DEBUG (with %r); INFO gets counts.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any

from mcp import Client

from reviewer.llm import LLM, LLMReply
from reviewer.mcp_clients import MCPToolError, call_tool
from reviewer.prompts import (
    JUDGE_FINDINGS,
    JUDGE_SYSTEM,
    JUDGE_TOOL,
    LLM_FIELDS,
    judge_user_message,
    number_lines,
)
from reviewer.state import Finding, ReviewState

logger = logging.getLogger(__name__)

WINDOW = 2  # lines either side, for the evidence check and for duplicates (your rule, 5.4)
MIN_FRAGMENT_CHARS = 10  # evidence shorter than this must equal a whole line
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
LINE_PREFIX = re.compile(r"^\s*\d+\|\s?")  # the "N| " the model sees in front of each code line (5.3)
JUDGE_CONTEXT = 5  # lines either side sent to the judge (5.5)
MAX_REASON_CHARS = 300
LLM_CHECK = "LLM check: "
NO_VERDICT = "no verdict from the LLM check (kept)"


@dataclass(frozen=True)
class Dropped:
    finding: Finding
    reason: str


@dataclass(frozen=True)
class CodeChecks:
    kept: list[Finding]  # the LLM findings that passed, possibly moved to their evidence line
    dropped: list[Dropped]


@dataclass(frozen=True)
class LLMCheck:
    kept: list[Finding]
    dropped: list[Dropped]
    reasons: list[str]  # the judge's reason for each kept finding, same order as kept (debug output)


class _Fail(Exception):
    """A finding failed a check; the message is the reason."""


def _normalize(text: str) -> str:
    return " ".join(text.split())


def evidence_lines(evidence: str) -> list[str]:
    """The evidence's non-blank lines, whitespace collapsed, with a copied "N| " prefix removed."""
    lines = (_normalize(LINE_PREFIX.sub("", line, count=1)) for line in evidence.splitlines())
    return [line for line in lines if line]


def line_matches(evidence: str, code: str) -> bool:
    """One normalized evidence line against one line of code: the whole line, or a fragment of 10+ characters."""
    code = _normalize(code)
    return evidence == code or (len(evidence) >= MIN_FRAGMENT_CHARS and evidence in code)


def find_evidence_line(evidence: list[str], window: dict[int, str], line: int) -> int | None:
    """The line nearest to `line` (within WINDOW; the earlier one on a tie) where the first evidence line matches,
    if every other evidence line also matches some line of the window. None if there is no such line."""
    rest = evidence[1:]
    if not all(any(line_matches(e, code) for code in window.values()) for e in rest):
        return None
    candidates = [n for n, code in window.items() if abs(n - line) <= WINDOW and line_matches(evidence[0], code)]
    return min(candidates, key=lambda n: (abs(n - line), n), default=None)


class _Checker:
    """Reads what the checks need from the analysis server; get_changed_functions once per file."""

    def __init__(self, state: ReviewState, analysis: Client):
        self.state = state
        self.analysis = analysis
        self.functions: dict[str, list[dict[str, Any]]] = {}

    async def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        return await call_tool(self.analysis, tool, {"repo_dir": self.state["repo_dir"], **arguments})

    async def check(self, finding: Finding) -> Finding:
        """The finding, moved to its evidence line, or _Fail with the reason."""
        changed = self.state["changed_lines"].get(finding.file)
        if not changed:
            raise _Fail("file is not a changed file in this PR")

        evidence = evidence_lines(finding.evidence)
        if not evidence:
            raise _Fail("evidence is empty")
        start = max(1, finding.line - WINDOW)
        end = finding.line + WINDOW + len(evidence) - 1  # room for evidence that spans several lines
        try:
            read = await self._call("read_code", {"file": finding.file, "start_line": start, "end_line": end})
        except MCPToolError:
            raise _Fail(f"line {finding.line} cannot be read (past the end of the file?)") from None
        window = dict(enumerate(read["content"].splitlines(), start=read["start_line"]))  # split like the server
        line = find_evidence_line(evidence, window, finding.line)
        if line is None:
            raise _Fail(f"evidence not found within {WINDOW} lines of line {finding.line}")

        if line not in changed and not (finding.category == "missing_test"
                                        and await self._is_changed_def(finding.file, line, window[line])):
            raise _Fail(f"line {line} is not a changed line")
        return finding if line == finding.line else finding.model_copy(update={"line": line})

    async def _is_changed_def(self, file: str, line: int, code: str) -> bool:
        """Is `line` the def line of a function that contains changed lines? A function's start_line includes its
        decorators, so the line must also read `def name(` or `async def name(`."""
        if file not in self.functions:
            try:
                result = await self._call("get_changed_functions",
                                          {"file": file, "lines": sorted(set(self.state["changed_lines"][file]))})
                self.functions[file] = result["functions"]
            except MCPToolError:
                self.functions[file] = []
        text = code.strip()
        return any(f["start_line"] <= line <= f["end_line"]
                   and text.startswith((f"def {f['name']}(", f"async def {f['name']}("))
                   for f in self.functions[file])


def _near(a: Finding, b: Finding) -> bool:
    return a.file == b.file and a.category == b.category and abs(a.line - b.line) <= WINDOW


def _describe(finding: Finding) -> str:
    who = f"{finding.source} {finding.rule_id}" if finding.rule_id else finding.source
    return f"{who} at {finding.file}:{finding.line}"


def remove_duplicates(findings: list[Finding], static: list[Finding]) -> tuple[list[Finding], list[Dropped]]:
    """Drop LLM findings near a static finding (same file and category, lines within +-2), then near a more
    severe (or, at equal severity, earlier) LLM finding."""
    kept: list[Finding] = []
    dropped: list[Dropped] = []
    for finding in sorted(findings, key=lambda f: (SEVERITY_RANK[f.severity], f.file, f.line)):
        twin = next((s for s in static if _near(finding, s)), None) or next((k for k in kept if _near(finding, k)),
                                                                            None)
        if twin is None:
            kept.append(finding)
        else:
            dropped.append(Dropped(finding, f"duplicate of {_describe(twin)}"))
    return sorted(kept, key=lambda f: (f.file, f.line)), dropped


async def check_findings(state: ReviewState, analysis: Client) -> CodeChecks:
    """Run the code checks on state["candidate_findings"]. MCPConnectionError is not caught (a lost server stops
    the review); a refused read only drops that finding."""
    checker = _Checker(state, analysis)
    passed: list[Finding] = []
    dropped: list[Dropped] = []
    for finding in state.get("candidate_findings", []):
        try:
            passed.append(await checker.check(finding))
        except _Fail as fail:
            dropped.append(Dropped(finding, str(fail)))
    kept, duplicates = remove_duplicates(passed, state.get("static_findings", []))
    dropped += duplicates
    for item in dropped:
        logger.info("dropped %r:%d: %s", item.finding.file, item.finding.line, item.reason)
    logger.info("code checks: %d kept, %d dropped", len(kept), len(dropped))
    return CodeChecks(kept=kept, dropped=dropped)


# --- (b) LLM check (5.5) ------------------------------------------------------------------------------------


async def _judge_item(state: ReviewState, analysis: Client, number: int, finding: Finding) -> dict[str, Any]:
    """One finding for the judge: its LLM fields, the numbered code around it, and has_tests for missing_test."""
    repo_dir = state["repo_dir"]
    item: dict[str, Any] = {"id": number, **finding.model_dump(include=set(LLM_FIELDS))}
    try:
        read = await call_tool(analysis, "read_code", {"repo_dir": repo_dir, "file": finding.file,
                                                       "start_line": max(1, finding.line - JUDGE_CONTEXT),
                                                       "end_line": finding.line + JUDGE_CONTEXT})
        item["code"] = number_lines(read["start_line"], read["content"])
    except MCPToolError:
        item["code"] = ""
    if finding.category == "missing_test":
        try:
            result = await call_tool(analysis, "get_changed_functions",
                                     {"repo_dir": repo_dir, "file": finding.file, "lines": [finding.line]})
            if result["functions"]:
                tests = await call_tool(analysis, "find_tests_for",
                                        {"repo_dir": repo_dir, "function_name": result["functions"][0]["name"]})
                item["has_tests"] = tests["has_tests"]
        except MCPToolError:
            pass  # no has_tests: the judge decides from the code alone
    return item


def parse_verdicts(reply: LLMReply, count: int) -> dict[int, tuple[bool, str]]:
    """id -> (keep, reason) from the judge_findings call. Ids outside 1..count, repeated ids (the first wins) and
    items with a non-boolean keep are ignored."""
    call = next((c for c in reply.tool_calls if c.name == JUDGE_FINDINGS), None)
    items = call.arguments.get("verdicts") if call is not None and isinstance(call.arguments, dict) else None
    if not isinstance(items, list):
        logger.warning("LLM check: no judge_findings verdicts in the reply")
        return {}
    verdicts: dict[int, tuple[bool, str]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        number, keep, reason = item.get("id"), item.get("keep"), item.get("reason")
        if (not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= count
                or number in verdicts or not isinstance(keep, bool)):
            continue
        reason = " ".join(reason.split()) if isinstance(reason, str) else ""
        verdicts[number] = (keep, reason[:MAX_REASON_CHARS] or "no reason given")
    return verdicts


async def llm_check(state: ReviewState, findings: list[Finding], analysis: Client, llm: LLM) -> LLMCheck:
    """Judge the LLM findings that passed the code checks in one LLM call. LLMError and MCPConnectionError are not
    caught (they stop the review)."""
    if not findings:
        return LLMCheck(kept=[], dropped=[], reasons=[])
    items = [await _judge_item(state, analysis, n, f) for n, f in enumerate(findings, start=1)]
    reply = await llm.chat([{"role": "system", "content": JUDGE_SYSTEM},
                            {"role": "user", "content": judge_user_message(items)}], [JUDGE_TOOL])
    verdicts = parse_verdicts(reply, len(findings))

    kept: list[Finding] = []
    reasons: list[str] = []
    dropped: list[Dropped] = []
    for number, finding in enumerate(findings, start=1):
        keep, reason = verdicts.get(number, (True, NO_VERDICT))
        logger.debug("LLM check %r:%d keep=%s reason=%r", finding.file, finding.line, keep, reason)
        if keep:
            kept.append(finding)
            reasons.append(reason)
        else:
            dropped.append(Dropped(finding, LLM_CHECK + reason))
    missing = len(findings) - len(verdicts)
    if missing:
        logger.warning("LLM check: no verdict for %d finding(s); kept", missing)
    logger.info("LLM check: %d kept, %d dropped", len(kept), len(dropped))
    return LLMCheck(kept=kept, dropped=dropped, reasons=reasons)


# --- live demo (5.4, 5.5): `uv run python -m reviewer.nodes.validate owner/repo N` -------------------------------


async def demo(repo: str, number: int) -> None:
    """Steps 1-4 (the LLM replies come from the cache when unchanged), the code checks, then the LLM check."""
    from reviewer.cli import check_allowed, parse_pr, safe
    from reviewer.config import load_settings
    from reviewer.graph import ReviewContext, build_graph
    from reviewer.llm import create_llm
    from reviewer.mcp_clients import open_servers
    from reviewer.nodes.investigate import investigate

    settings = load_settings()
    pr = parse_pr(repo, number)
    check_allowed(settings, pr)
    llm = create_llm(settings)
    workspace = settings.workspace_dir.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    async with open_servers(settings, workspace) as servers:
        context = ReviewContext(github=servers.github, analysis=servers.analysis, workspace_dir=workspace)
        state = await build_graph().ainvoke({"pr": pr}, context=context)
        if not state.get("changed_files"):
            print("No Python files changed.")
            return
        state.update(await investigate(state, servers.analysis, llm, settings.max_agent_rounds))
        checks = await check_findings(state, servers.analysis)
        judged = await llm_check(state, checks.kept, servers.analysis, llm)

    print(f"{pr.full_name}#{pr.number}: {len(state['static_findings'])} static, "
          f"{len(state['candidate_findings'])} LLM candidate(s), {len(checks.kept)} after code checks, "
          f"{len(judged.kept)} after the LLM check")
    for f, reason in zip(judged.kept, judged.reasons, strict=True):
        print(f"  kept     {safe(f.file)}:{f.line} {f.category}/{f.severity}: {safe(f.message)}")
        print(f"           judge: {safe(reason)}")
    for d in [*checks.dropped, *judged.dropped]:
        print(f"  dropped  {safe(d.finding.file)}:{d.finding.line} {d.finding.category}: {safe(d.reason)}")
    print(f"LLM {llm.provider.name}: {llm.calls} call(s), {llm.cache_hits} cache hit(s)")


if __name__ == "__main__":
    import asyncio
    import sys

    from reviewer.logging_setup import setup_logging

    setup_logging("WARNING")
    if len(sys.argv) != 3:
        print("Usage: python -m reviewer.nodes.validate owner/repo N", file=sys.stderr)
        sys.exit(2)
    asyncio.run(demo(sys.argv[1], int(sys.argv[2])))
