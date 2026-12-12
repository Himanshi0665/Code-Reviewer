"""run_lint: bugs and bad patterns from ruff, run as a subprocess with JSON output.

Safety choices (reviewed code is untrusted). Each was checked by experiment:
- `--isolated`: ignore every config file: the repo's ruff.toml / .ruff.toml /
  pyproject.toml, parent folders' configs (including our own pyproject.toml)
  and the user-level config. The repo cannot switch rules off.
- `--no-fix`: a repo config with `fix = true` would otherwise rewrite the reviewed files.
- `--no-cache`: otherwise ruff writes `.ruff_cache/` into the reviewed repo.
- `--ignore-noqa`: disables every suppression comment (`# noqa`, `# ruff: noqa`,
  `# flake8: noqa`, `# ruff: ignore[...]`, `# ruff: file-ignore[...]`, `# ruff: disable[...]`).
- `--` before the file list: a file named like an option (e.g. `-v.py`) is still a file.
- `sys.executable -m ruff`: our own pinned ruff, not whatever is first on PATH.

Rules: a fixed list (see LINT_RULES), so results do not change with ruff's defaults.
"""

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_py_files, resolve_repo_dir
from analysis_server.schemas import LintIssue, LintResult, ScanFileError

logger = logging.getLogger(__name__)

RUFF_TIMEOUT_SECONDS = 60
# F: Pyflakes (unused imports, undefined names); E4/E7/E9: import, statement
# (e.g. bare except) and syntax errors; B: bugbear (likely bugs, e.g. mutable
# default arguments). No style rules; no S rules (bandit covers security).
LINT_RULES = "F,E4,E7,E9,B"
SYNTAX_ERROR_CODE = "invalid-syntax"
# ruff exits with 0 (no issues) or 1 (issues found); 2 means it failed.
OK_EXIT_CODES = (0, 1)


def run_lint(workspace: Path, repo_dir: str, files: list[str]) -> LintResult:
    """Run ruff on `files` (paths relative to the repository) and return its findings.

    Files with a syntax error are reported in `errors`; the other files are still linted.
    Raises AnalysisError for bad input, a ruff failure or a timeout.
    """
    repo = resolve_repo_dir(workspace, repo_dir)
    targets = resolve_py_files(repo, files)

    command = [
        sys.executable, "-m", "ruff", "check",
        "--isolated", "--no-cache", "--no-fix", "--ignore-noqa",
        "--output-format", "json", "--select", LINT_RULES,
        "--", *targets,
    ]  # fmt: skip
    try:
        completed = subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=RUFF_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise AnalysisError(f"ruff timed out after {RUFF_TIMEOUT_SECONDS}s") from None

    if completed.returncode not in OK_EXIT_CODES:
        raise AnalysisError(
            f"ruff failed with exit code {completed.returncode}: {_tail(completed.stderr)}"
        )
    try:
        records = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise AnalysisError("ruff did not return valid JSON") from None

    issues: list[LintIssue] = []
    errors: dict[str, ScanFileError] = {}  # one entry per file with a syntax error
    for record in records:
        file = _relative_name(repo, record["filename"])
        if record.get("code") == SYNTAX_ERROR_CODE:
            errors.setdefault(file, ScanFileError(file=file, reason=f"syntax error: {record['message']}"))
        else:
            issues.append(_to_issue(file, record))

    result = LintResult(issues=issues, errors=list(errors.values()))
    logger.info(
        "ruff linted %d file(s): %d issue(s), %d error(s)",
        len(targets), len(result.issues), len(result.errors),
    )  # fmt: skip
    return result


def _to_issue(file: str, record: dict[str, Any]) -> LintIssue:
    return LintIssue(
        file=file,
        line=record["location"]["row"],
        column=record["location"]["column"],
        end_line=record["end_location"]["row"],
        code=record["code"],
        name=record.get("name") or "",
        message=record["message"],
        url=record.get("url"),
    )


def _relative_name(repo: Path, name: str) -> str:
    """ruff reports absolute paths; return the path relative to the repository."""
    path = Path(name)
    try:
        return path.resolve().relative_to(repo).as_posix()
    except ValueError:
        return path.as_posix()


def _tail(text: str, limit: int = 500) -> str:
    """Last part of stderr, for error messages."""
    text = (text or "").strip()
    return text[-limit:] if text else "(no error output)"
