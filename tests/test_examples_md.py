"""8.4: docs/examples.md shows real outputs. Re-run its Code Analysis tool calls, and check the PR #7 run against
the committed evaluation results and the refusal against the CLI's own message."""

import json
import re
from pathlib import Path

import pytest
from mcp import Client

from analysis_server import server
from reviewer import cli
from reviewer.config import Settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples.md"
RESULTS = ROOT / "evals" / "results" / "groq-20261223T103706Z.json"
FIXTURES = (Path(__file__).parent / "fixtures").resolve()
TOOL_PREFIX = "mcp__code-analysis__"


def text_blocks(section: str) -> list[list[str]]:
    """The ```text blocks of one `## ` section, as lists of lines."""
    text = EXAMPLES.read_text(encoding="utf-8")
    start = text.index(f"\n## {section}")
    end = text.find("\n## ", start + 1)
    body = text[start:] if end == -1 else text[start:end]
    return [block.splitlines() for block in re.findall(r"```text\n(.*?)\n```", body, re.DOTALL)]


def tool_calls() -> list[tuple[str, dict, str, str]]:
    """(tool, arguments, "result" or "error", recorded text) for every call shown in section 1."""
    calls = []
    for block in text_blocks("1. "):
        for line, reply in zip(block[::2], block[1::2], strict=True):
            match = re.fullmatch(rf"call {TOOL_PREFIX}(\w+) (\{{.*\}})", line)
            assert match, line
            kind, _, recorded = reply.partition(" ")
            assert kind in ("result", "error"), reply
            calls.append((match[1], json.loads(match[2]), kind, recorded))
    return calls


def pr7_record() -> dict:
    results = json.loads(RESULTS.read_text(encoding="utf-8"))
    (record,) = [p for p in results["prs"] if p["pr"] == 7]
    return record


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_section_1_shows_the_runs_calls():
    calls = tool_calls()
    assert [c[0] for c in calls] == ["run_security_scan", "run_lint", "find_tests_for", "get_changed_functions",
                                     "find_callers", "find_tests_for", "read_code", "read_code"]
    assert [c[2] for c in calls].count("error") == 1


@pytest.mark.anyio
async def test_every_recorded_tool_result_is_what_the_server_returns(monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES))
    async with Client(server.mcp) as client:
        for name, arguments, kind, recorded in tool_calls():
            result = await client.call_tool(name, arguments)
            assert result.is_error is (kind == "error"), name
            if kind == "error":
                got = result.content[0].text
            else:  # what Claude Code receives: structuredContent as compact JSON
                got = json.dumps(result.structured_content, separators=(",", ":"), ensure_ascii=False)
            assert got == recorded, f"{name} {arguments}"


def test_pr7_run_matches_the_evaluation_results():
    record = pr7_record()
    stdout, stderr = text_blocks("2. ")

    assert f"head {record['head_sha'][:7]}," in stdout[1]
    findings = []
    for i, line in enumerate(stdout):
        match = re.fullmatch(r"  \[\d+\] (\S+):(\d+)  (\S+)  (\S+)", line)
        if match:
            severity = next(s for s in reversed(stdout[:i]) if s in ("HIGH", "MEDIUM", "LOW")).lower()
            evidence = stdout[i + 2].removeprefix("    > ")
            findings.append({"file": match[1], "line": int(match[2]), "category": match[3], "source": match[4],
                             "severity": severity, "message": stdout[i + 1].strip(), "evidence": evidence})
    keys = ("file", "line", "category", "source", "severity", "message", "evidence")
    assert findings == [{k: f[k] for k in keys} for f in record["final_findings"]]

    n = len(record["dropped_findings"])
    start = stdout.index(f"Dropped ({n}):") + 1
    for line, entry in zip(stdout[start:start + n], record["dropped_findings"], strict=True):
        f = entry["finding"]
        assert line == f"  {f['file']}:{f['line']}  {f['category']}  {f['source']}: {entry['reason']}"
    assert f"after {record['rounds']} round(s)" in stderr[-3]
    assert not any(line.startswith("time=") for line in stderr)  # the stated filter


def test_refusal_is_the_clis_message():
    ((line,),) = text_blocks("3. ")
    settings = Settings(_env_file=None, allowed_repos="Himanshi0665/demo-repo")
    with pytest.raises(cli.NotAllowedError) as refused:
        cli.check_allowed(settings, cli.parse_pr("psf/requests", 6963))
    assert line == f"Error: {refused.value}"
