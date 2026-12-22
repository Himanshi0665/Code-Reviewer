"""Node investigate (5.3): the LLM agent loop that finds problems the scanners cannot.

Before round 1, without the LLM, the changed code is read (the changed functions, plus changed lines outside
functions, at most MAX_CHANGED_CODE_LINES) and put inside the first message's JSON (approved, 5.3). That saves
the model 1-2 rounds of reading.

Each round is one LLM call. The model may call read_code, find_callers and find_tests_for on our Code Analysis
server, and ends by calling report_findings. The loop stops after `max_rounds` (MAX_AGENT_ROUNDS, D8); the last
round offers only report_findings.

How MCP tools reach the LLM (decided in 5.3): short tool definitions written here, not the server's own
schemas (about 1,350 tokens for all 6). `repo_dir` is not a parameter: the node fills it in, so the model cannot
point a tool at another folder in the workspace. A test checks these definitions against the server's schemas.

Tokens (Groq: 8,000 per minute): short definitions, at most MAX_READ_LINES per read_code, compact JSON tool
results, at most MAX_TOOL_RESULT_CHARS each.

Security (D14): everything from the repository is untrusted. It reaches the model only inside JSON strings
(ensure_ascii, so control and bidi characters are escaped). Code content is never logged.
"""

import json
import logging
from typing import Any

from mcp import Client

from reviewer.llm import LLM, ToolCall
from reviewer.mcp_clients import MCPToolError, call_tool
from reviewer.prompts import (
    REPORT_FINDINGS,
    REPORT_FINDINGS_TOOL,
    findings_from_report,
    investigate_system,
    investigate_user_message,
    line_ranges,
    number_lines,
)
from reviewer.state import Finding, ReviewState

logger = logging.getLogger(__name__)

MAX_CHANGED_CODE_LINES = 120  # your cap (5.3): round 1 is ~1,900 tokens before any code
MAX_READ_LINES = 80  # per read_code call from the model (the server allows 200)
MAX_TOOL_RESULT_CHARS = 4000
MAX_LIST_ITEMS = 20  # callers / test references shown to the model
NUDGE = "Call a tool or report_findings."
LAST_ROUND = "Last round: call report_findings now."


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(properties)},
    }}


FUNCTION_NAME = {"type": "string", "description": "Plain name, e.g. total (not Cart.total)"}
ANALYSIS_TOOLS = [
    _tool("read_code", f"Read lines of a file, at most {MAX_READ_LINES} per call.", {
        "file": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}),
    _tool("find_callers", "Where a function is called (matched by name only).", {"function_name": FUNCTION_NAME}),
    _tool("find_tests_for", "Whether test files refer to a function (matched by name only).",
          {"function_name": FUNCTION_NAME}),
]
TOOLS = [*ANALYSIS_TOOLS, REPORT_FINDINGS_TOOL]


def _json(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=True)


# --- the changed code, before round 1 ----------------------------------------------------------------------


def _runs(lines: list[int]) -> list[tuple[int, int]]:
    """[3, 4, 5, 9] -> [(3, 5), (9, 9)]"""
    runs: list[tuple[int, int]] = []
    for n in sorted(set(lines)):
        if runs and n == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


def _merge(parts: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Sorted (start, end, name) parts with overlaps joined (e.g. a nested function inside a changed one)."""
    merged: list[tuple[int, int, str]] = []
    for start, end, name in sorted(parts):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]), merged[-1][2])
        else:
            merged.append((start, end, name))
    return merged


async def read_changed_code(state: ReviewState, analysis: Client) -> tuple[dict[str, str], list[str]]:
    """The changed functions and other changed lines as numbered code, at most MAX_CHANGED_CODE_LINES in all.

    Returns (file -> code, parts not shown). A part that does not fit the remaining budget is listed as
    "file:start-end name" instead, and the model can read it. A file our tools cannot parse (e.g. a syntax error)
    is listed by its changed lines.
    """
    repo_dir = state["repo_dir"]
    budget = MAX_CHANGED_CODE_LINES
    code: dict[str, str] = {}
    not_shown: list[str] = []
    for file, lines in sorted(state["changed_lines"].items()):
        if not lines:
            continue
        try:
            result = await call_tool(analysis, "get_changed_functions",
                                     {"repo_dir": repo_dir, "file": file, "lines": sorted(set(lines))})
        except MCPToolError:
            not_shown.append(f"{file}:{line_ranges(lines)}")
            continue
        parts = [(f["start_line"], f["end_line"], f["qualified_name"]) for f in result["functions"]]
        parts += [(start, end, "") for start, end in _runs(result["lines_outside_functions"])]
        blocks = []
        for start, end, name in _merge(parts):
            size = end - start + 1
            if size > budget:
                not_shown.append(f"{file}:{start}-{end} {name}".rstrip())
                continue
            read = await call_tool(analysis, "read_code",
                                   {"repo_dir": repo_dir, "file": file, "start_line": start, "end_line": end})
            blocks.append(number_lines(read["start_line"], read["content"]))
            budget -= size
        if blocks:
            code[file] = "\n...\n".join(blocks)
    return code, not_shown


# --- tools the model calls ---------------------------------------------------------------------------------


class BadArguments(Exception):
    """The model's arguments for a tool are missing or of the wrong type (sent back to it as an error)."""


def _int(arguments: dict[str, Any], name: str) -> int:
    value = arguments.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise BadArguments(f"{name} must be an integer")
    return value


def _str(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value:
        raise BadArguments(f"{name} must be a non-empty string")
    return value


async def _read_code(analysis: Client, repo_dir: str, arguments: dict[str, Any]) -> Any:
    file, start = _str(arguments, "file"), _int(arguments, "start_line")
    end = _int(arguments, "end_line")
    cut = end - start + 1 > MAX_READ_LINES
    end = start + MAX_READ_LINES - 1 if cut else end
    read = await call_tool(analysis, "read_code", {"repo_dir": repo_dir, "file": file, "start_line": start,
                                                   "end_line": end})
    data = {"file": read["file"], "lines": f"{read['start_line']}-{read['end_line']} of {read['total_lines']}",
            "code": number_lines(read["start_line"], read["content"])}
    if cut:
        data["note"] = f"cut to {MAX_READ_LINES} lines"
    return data


def _short_list(items: list[str], truncated: bool) -> dict[str, Any]:
    data: dict[str, Any] = {"items": items[:MAX_LIST_ITEMS]}
    if len(items) > MAX_LIST_ITEMS or truncated:
        data["more"] = True
    return data


async def _find_callers(analysis: Client, repo_dir: str, arguments: dict[str, Any]) -> Any:
    result = await call_tool(analysis, "find_callers",
                             {"repo_dir": repo_dir, "function_name": _str(arguments, "function_name")})
    items = [f"{c['file']}:{c['line']}" + (f" in {c['caller_function']}" if c.get("caller_function") else "")
             for c in result["callers"]]
    return {"callers": _short_list(items, result["truncated"])}


async def _find_tests_for(analysis: Client, repo_dir: str, arguments: dict[str, Any]) -> Any:
    result = await call_tool(analysis, "find_tests_for",
                             {"repo_dir": repo_dir, "function_name": _str(arguments, "function_name")})
    items = [f"{r['file']}:{r['line']} {r['kind']}" for r in result["references"]]
    return {"has_tests": result["has_tests"], "references": _short_list(items, result["truncated"])}


HANDLERS = {"read_code": _read_code, "find_callers": _find_callers, "find_tests_for": _find_tests_for}


async def run_tool(call: ToolCall, analysis: Client, repo_dir: str) -> str:
    """One tool call from the model, as the text of its tool message. Mistakes (unknown tool, bad arguments, a
    refused call) go back to the model as "Error: ..." so it can correct itself. MCPConnectionError is not caught:
    a lost server stops the review."""
    handler = HANDLERS.get(call.name)
    if handler is None:
        return f"Error: unknown tool {call.name[:50]!r}. Use read_code, find_callers, find_tests_for or report_findings."
    if call.arguments is None:
        return "Error: arguments must be a JSON object"
    try:
        text = _json(await handler(analysis, repo_dir, call.arguments))
    except (BadArguments, MCPToolError) as exc:
        return f"Error: {exc}"
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + "...(cut)"
    return text


# --- the loop ------------------------------------------------------------------------------------------------


async def investigate(state: ReviewState, analysis: Client, llm: LLM, max_rounds: int) -> dict[str, list[Finding]]:
    """Run the agent loop for one PR and return {"candidate_findings": [...]} (source "llm"; 5.4 checks them)."""
    repo_dir = state["repo_dir"]
    changed_code, not_shown = await read_changed_code(state, analysis)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": investigate_system(max_rounds)},
        {"role": "user", "content": investigate_user_message(state, changed_code, not_shown)},
    ]
    for round_number in range(1, max_rounds + 1):
        tools = TOOLS
        if round_number == max_rounds:
            messages.append({"role": "user", "content": LAST_ROUND})
            tools = [REPORT_FINDINGS_TOOL]
        tokens_before = llm.tokens
        reply = await llm.chat(messages, tools)
        names = [call.name[:50] for call in reply.tool_calls]
        logger.info("investigate round %d: %d tokens, tools %s", round_number, llm.tokens - tokens_before, names)

        report = next((call for call in reply.tool_calls if call.name == REPORT_FINDINGS), None)
        if report is not None:
            findings = findings_from_report(report.arguments)
            logger.info("investigate: %d candidate finding(s) after %d round(s)", len(findings), round_number)
            return {"candidate_findings": findings}

        messages.append(reply.to_message())
        if not reply.tool_calls:
            messages.append({"role": "user", "content": NUDGE})
            continue
        for call in reply.tool_calls:
            content = await run_tool(call, analysis, repo_dir)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content})

    logger.warning("investigate: no report_findings after %d rounds; no candidate findings", max_rounds)
    return {"candidate_findings": []}


# --- live demo (5.3): `uv run python -m reviewer.nodes.investigate owner/repo N` -----------------------------


async def demo(repo: str, number: int) -> None:
    """Steps 1-3 of the graph, then investigate. Prints the candidate findings and the LLM usage."""
    from reviewer.cli import check_allowed, parse_pr, safe
    from reviewer.config import load_settings
    from reviewer.graph import ReviewContext, build_graph
    from reviewer.llm import create_llm
    from reviewer.mcp_clients import open_servers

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
        result = await investigate(state, servers.analysis, llm, settings.max_agent_rounds)

    print(f"{pr.full_name}#{pr.number}: {len(result['candidate_findings'])} candidate finding(s)")
    for f in result["candidate_findings"]:
        print(f"  {safe(f.file)}:{f.line} {f.category}/{f.severity}: {safe(f.message)}")
        print(f"    evidence: {safe(f.evidence)}")
    print(f"LLM {llm.provider.name} {llm.model}: {llm.calls} call(s), {llm.cache_hits} cache hit(s), "
          f"{llm.tokens} tokens")


if __name__ == "__main__":
    import asyncio
    import sys

    from reviewer.logging_setup import setup_logging

    setup_logging("WARNING")
    logging.getLogger(__name__).setLevel(logging.INFO)
    if len(sys.argv) != 3:
        print("Usage: python -m reviewer.nodes.investigate owner/repo N", file=sys.stderr)
        sys.exit(2)
    asyncio.run(demo(sys.argv[1], int(sys.argv[2])))
