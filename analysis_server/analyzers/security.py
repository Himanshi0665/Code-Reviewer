"""run_security_scan: security issues from bandit, run as a subprocess with JSON output.

Safety choices (reviewed code is untrusted):
- `--ignore-nosec`: a PR must not be able to hide a finding with a `# nosec` comment.
- Files are listed one by one, never `-r`, and no `-c`: then bandit does not load a
  `.bandit` config from the reviewed repo, so the repo cannot switch checks off.
- `--` before the file list: a file named like an option (e.g. `-v.py`) is still a file.
- `sys.executable -m bandit`: our own pinned bandit, not whatever is first on PATH.
- bandit only parses the code (static analysis); it never runs it.
"""

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_file, resolve_repo_dir
from analysis_server.schemas import ScanFileError, SecurityIssue, SecurityScanResult

logger = logging.getLogger(__name__)

BANDIT_TIMEOUT_SECONDS = 60
# bandit exits with 0 (no issues) or 1 (issues found). Anything else is a failure.
OK_EXIT_CODES = (0, 1)


def run_security_scan(workspace: Path, repo_dir: str, files: list[str]) -> SecurityScanResult:
    """Run bandit on `files` (paths relative to the repository) and return its findings.

    Files with a syntax error are reported in `errors`; the other files are still scanned.
    Raises AnalysisError for bad input, a bandit failure or a timeout.
    """
    repo = resolve_repo_dir(workspace, repo_dir)
    targets = _check_files(repo, files)

    command = [
        sys.executable, "-m", "bandit",
        "-f", "json", "-q", "--ignore-nosec",
        "--", *targets,
    ]  # fmt: skip
    try:
        completed = subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=BANDIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise AnalysisError(f"bandit timed out after {BANDIT_TIMEOUT_SECONDS}s") from None

    if completed.returncode not in OK_EXIT_CODES:
        raise AnalysisError(
            f"bandit failed with exit code {completed.returncode}: {_tail(completed.stderr)}"
        )
    try:
        report = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise AnalysisError("bandit did not return valid JSON") from None

    result = SecurityScanResult(
        issues=[_to_issue(item) for item in report.get("results", [])],
        errors=[
            ScanFileError(file=_clean_name(item.get("filename", "")), reason=item.get("reason", ""))
            for item in report.get("errors", [])
        ],
    )
    logger.info(
        "bandit scanned %d file(s): %d issue(s), %d error(s)",
        len(targets), len(result.issues), len(result.errors),
    )  # fmt: skip
    return result


def _check_files(repo: Path, files: list[str]) -> list[str]:
    """Check every file is a safe .py file in the repo; return repo-relative paths, no duplicates."""
    if not files:
        raise AnalysisError("files must contain at least one file")
    targets: list[str] = []
    for file in files:
        if not file.lower().endswith(".py"):
            raise AnalysisError(f"Only Python (.py) files can be scanned: '{file}'")
        relative = resolve_file(repo, file).relative_to(repo).as_posix()
        if relative not in targets:
            targets.append(relative)
    return targets


def _to_issue(item: dict[str, Any]) -> SecurityIssue:
    cwe = item.get("issue_cwe") or {}
    return SecurityIssue(
        file=_clean_name(item["filename"]),
        line=item["line_number"],
        test_id=item["test_id"],
        test_name=item.get("test_name", ""),
        severity=item["issue_severity"].lower(),
        confidence=item["issue_confidence"].lower(),
        cwe_id=cwe.get("id") or None,
        message=item["issue_text"],
        code=item.get("code", ""),
    )


def _clean_name(name: str) -> str:
    """bandit writes '.\\db.py' on Windows and './db.py' elsewhere; return 'db.py'."""
    return Path(name).as_posix()


def _tail(text: str, limit: int = 500) -> str:
    """Last part of stderr, for error messages (bandit's errors are at the end)."""
    text = (text or "").strip()
    return text[-limit:] if text else "(no error output)"
