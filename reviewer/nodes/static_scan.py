"""Step 3, static_scan: bandit and ruff findings on the PR's changed lines, through the Code Analysis server.

No LLM (D5). Calls `run_security_scan` and `run_lint` on the changed .py files, keeps only issues
whose reported line is a changed (added) line, and turns each into a Finding with `rule_id` set.
Evidence is the reported line itself, read with `read_code`, so 5.4 can compare it with the file.

Rules (4.4, approved):
- bandit -> category `security`, bandit's severity (`undefined` -> `low`).
- ruff -> `error_handling` for E722 (bare `except`), otherwise `bug`; severity `low`.
- B101 (`assert` used) is dropped in test files only. pytest tests are made of asserts. In app
  code an assert is still reported, because `python -O` removes it.
- A file the scanner could not analyze (e.g. a syntax error) is a warning in the log, not a Finding.

How the analysis client reaches a graph node is decided in 4.5; here it is a parameter.
"""

import logging
from pathlib import PurePosixPath
from typing import Any

from mcp import Client
from pydantic import BaseModel, ValidationError

from analysis_server.schemas import (
    LintIssue,
    LintResult,
    ReadCodeResult,
    SecurityIssue,
    SecurityScanResult,
)
from reviewer.mcp_clients import call_tool
from reviewer.state import Category, Finding, ReviewState, Severity

logger = logging.getLogger(__name__)

SECURITY_TOOL = "run_security_scan"
LINT_TOOL = "run_lint"
BATCH_SIZE = 50  # the server's MAX_FILES_PER_CALL (2.3)

ERROR_HANDLING_RULES = frozenset({"E722"})  # bare `except`
TEST_FILE_IGNORED_RULES = frozenset({"B101"})  # `assert` used
BANDIT_SEVERITY: dict[str, Severity] = {"high": "high", "medium": "medium", "low": "low", "undefined": "low"}
TEST_DIR_NAMES = frozenset({"tests", "test"})


class StaticScanError(Exception):
    """A scanner gave a response we did not expect."""


def is_test_file(path: str) -> bool:
    """test_*.py, *_test.py, or a .py file inside a tests/ or test/ folder (case-insensitive).

    The same rule as the analysis server's find_tests_for (1.6). It is repeated here, not imported, so the
    reviewer depends only on the server's tools and result schemas. A test checks that the two agree.
    """
    parts = [part.lower() for part in PurePosixPath(path).parts]
    name = parts[-1]
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py") or any(p in TEST_DIR_NAMES for p in parts[:-1])
    )


async def static_scan(state: ReviewState, analysis: Client) -> dict[str, Any]:
    """Return `{"static_findings": [...]}` for the PR checked out in `state["repo_dir"]`."""
    files = state["changed_files"]
    changed = {file: set(lines) for file, lines in state["changed_lines"].items()}
    repo_dir = state["repo_dir"]
    if not files:
        return {"static_findings": []}

    findings: list[Finding] = []
    for issue in await _scan(analysis, SECURITY_TOOL, SecurityScanResult, repo_dir, files):
        if issue.line in changed.get(issue.file, ()) and not _ignored(issue.test_id, issue.file):
            findings.append(await _bandit_finding(analysis, repo_dir, issue))
    for issue in await _scan(analysis, LINT_TOOL, LintResult, repo_dir, files):
        if issue.line in changed.get(issue.file, ()) and not _ignored(issue.code, issue.file):
            findings.append(await _ruff_finding(analysis, repo_dir, issue))

    findings.sort(key=lambda f: (f.file, f.line, f.source, f.rule_id or ""))
    logger.info("Static scan: %d finding(s) on changed lines in %d file(s)", len(findings), len(files))
    return {"static_findings": findings}


def _ignored(rule: str, file: str) -> bool:
    return rule in TEST_FILE_IGNORED_RULES and is_test_file(file)


async def _scan(analysis: Client, tool: str, model: type[SecurityScanResult] | type[LintResult],
                repo_dir: str, files: list[str]) -> list[Any]:
    """All issues for `files`, in batches the server accepts. A batch whose results were cut is scanned again
    one file per call, so a cut never hides an issue in another file."""
    results = []  # (files scanned, result)
    for start in range(0, len(files), BATCH_SIZE):
        batch = files[start:start + BATCH_SIZE]
        result = await _call(analysis, tool, model, {"repo_dir": repo_dir, "files": batch})
        if result.truncated and len(batch) > 1:
            for file in batch:
                results.append(([file], await _call(analysis, tool, model, {"repo_dir": repo_dir, "files": [file]})))
        else:
            results.append((batch, result))

    issues: list[Any] = []
    for scanned, result in results:
        if result.truncated:  # one file with more issues than the server returns (most severe kept)
            logger.warning("%s cut its results for %s; some issues may be missing", tool, ", ".join(scanned))
        for error in result.errors:  # never log the reason: it can quote the file's code
            logger.warning("%s could not analyze %s; no findings from it", tool, error.file)
        issues.extend(result.issues)
    return issues


async def _call[M: BaseModel](analysis: Client, tool: str, model: type[M], arguments: dict[str, Any]) -> M:
    data = await call_tool(analysis, tool, arguments)
    try:
        return model.model_validate(data)
    except ValidationError:
        raise StaticScanError(f"Unexpected {tool} response") from None


async def _evidence(analysis: Client, repo_dir: str, file: str, line: int) -> str:
    """The reported line without its indentation; the 3 lines around it if that line is blank."""
    text = await _read(analysis, repo_dir, file, line, line)
    if text.strip():
        return text.strip()
    return await _read(analysis, repo_dir, file, max(1, line - 1), line + 1)


async def _read(analysis: Client, repo_dir: str, file: str, start: int, end: int) -> str:
    arguments = {"repo_dir": repo_dir, "file": file, "start_line": start, "end_line": end}
    return (await _call(analysis, "read_code", ReadCodeResult, arguments)).content


async def _bandit_finding(analysis: Client, repo_dir: str, issue: SecurityIssue) -> Finding:
    return Finding(
        file=issue.file, line=issue.line, category="security", severity=BANDIT_SEVERITY[issue.severity],
        message=f"{issue.test_id} {issue.test_name}: {issue.message}",
        evidence=await _evidence(analysis, repo_dir, issue.file, issue.line), source="bandit", rule_id=issue.test_id,
    )


async def _ruff_finding(analysis: Client, repo_dir: str, issue: LintIssue) -> Finding:
    category: Category = "error_handling" if issue.code in ERROR_HANDLING_RULES else "bug"
    return Finding(
        file=issue.file, line=issue.line, category=category, severity="low",
        message=f"{issue.code} {issue.name}: {issue.message}",
        evidence=await _evidence(analysis, repo_dir, issue.file, issue.line), source="ruff", rule_id=issue.code,
    )
