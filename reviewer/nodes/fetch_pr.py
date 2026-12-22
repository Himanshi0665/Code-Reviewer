"""Step 1, fetch_pr: PR info, changed Python files, changed lines and CI status from GitHub's server.

No LLM (D5). Uses one tool, `pull_request_read`, with four methods: `get`, `get_files` (paged),
`get_diff`, `get_check_runs` (CI from check runs, not `get_status`: GitHub Actions reports check
runs and the combined status stays empty, 3.3).

The PR description (`body`) is never read (D14). How the GitHub client reaches a graph node is
decided in 4.5; here it is a parameter.
"""

import logging
from typing import Any

from mcp import Client
from pydantic import ValidationError

from reviewer.diff_parser import DiffParseError, changed_lines
from reviewer.mcp_clients import MCPToolError, call_tool
from reviewer.state import CIStatus, PRInfo, PRRef, ReviewState

logger = logging.getLogger(__name__)

TOOL = "pull_request_read"
PER_PAGE = 100  # GitHub's maximum
MAX_FILE_PAGES = 30  # 3000 files: GitHub's own limit for listing a PR's files
MAX_CHECK_PAGES = 10
MAX_PY_FILES = 300  # reviewing more is unrealistic for an LLM
MAX_DIFF_CHARS = 2_000_000

# Check run conclusions (GitHub REST docs). A completed run with any of these means CI failed.
FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}


class FetchPRError(Exception):
    """The PR could not be fetched as expected (unexpected response, or over a limit)."""


class PRNotFoundError(FetchPRError):
    """GitHub answered 404: no such PR, no such repo, or a repo our public-only token cannot see."""


class GitHubAuthError(FetchPRError):
    """GitHub rejected the read token (401 Bad credentials): invalid or expired."""


# GitHub's server puts the HTTP status in the tool error text (4.6, recorded live):
# "failed to get pull request: GET https://api.github.com/repos/o/r/pulls/999: 404 Not Found []"
# "... /pulls/1: 401 Bad credentials []". The text is the only signal the server gives.
NOT_FOUND = ": 404 Not Found"
BAD_CREDENTIALS = ": 401 Bad credentials"


async def _get(github: Client, pr: PRRef) -> Any:
    """The first call of a review, so a missing PR or a rejected token shows up here with a clear message."""
    try:
        return await _read(github, "get", pr)
    except MCPToolError as exc:
        if NOT_FOUND in str(exc):
            raise PRNotFoundError(f"PR {pr.full_name}#{pr.number} was not found. Check the PR number, and that "
                                  "the repository exists and is public (D18).") from None
        if BAD_CREDENTIALS in str(exc):
            raise GitHubAuthError("GitHub rejected the read token (invalid or expired). Create a new one "
                                  "(see docs/github_server.md).") from None
        raise


def _unexpected(method: str, pr: PRRef) -> FetchPRError:
    # Never include the response itself: it is untrusted PR content and could be large.
    return FetchPRError(f"Unexpected {method} response for {pr.full_name}#{pr.number}")


def ci_status(check_runs: list[dict[str, Any]]) -> CIStatus:
    """CI status from check runs: none / failure / pending / success.

    A known failure wins over runs that are still going: the PR already has a failing check.
    """
    if not check_runs:
        return "none"
    if any(run["status"] == "completed" and run["conclusion"] in FAILED_CONCLUSIONS for run in check_runs):
        return "failure"
    if any(run["status"] != "completed" for run in check_runs):
        return "pending"
    return "success"  # every run completed with success, neutral or skipped


async def _read(github: Client, method: str, pr: PRRef, **extra: Any) -> Any:
    args = {"method": method, "owner": pr.owner, "repo": pr.repo, "pullNumber": pr.number, **extra}
    return await call_tool(github, TOOL, args)


def _pr_info(data: Any, ci: CIStatus, pr: PRRef) -> PRInfo:
    """Build PRInfo from the `get` response. `body` (the description) is not read (D14)."""
    try:
        return PRInfo(
            title=data["title"],
            author=data["user"]["login"],
            head_sha=data["head"]["sha"],
            base_ref=data["base"]["ref"],
            url=data["html_url"],
            ci_status=ci,
        )
    except (KeyError, TypeError, ValidationError) as exc:
        raise _unexpected("get", pr) from exc


async def _all_files(github: Client, pr: PRRef) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for page in range(1, MAX_FILE_PAGES + 1):
        batch = await _read(github, "get_files", pr, page=page, perPage=PER_PAGE)
        if not isinstance(batch, list):
            raise _unexpected("get_files", pr)
        files.extend(batch)
        if len(batch) < PER_PAGE:
            return files
    raise FetchPRError(f"{pr.full_name}#{pr.number} changes more than {MAX_FILE_PAGES * PER_PAGE} files")


def _python_files(files: list[dict[str, Any]], pr: PRRef) -> list[str]:
    try:
        names = sorted({f["filename"] for f in files if f["filename"].endswith(".py") and f["status"] != "removed"})
    except (KeyError, TypeError, AttributeError) as exc:
        raise _unexpected("get_files", pr) from exc
    if len(names) > MAX_PY_FILES:
        raise FetchPRError(f"{pr.full_name}#{pr.number} changes {len(names)} Python files (limit {MAX_PY_FILES})")
    return names


async def _changed_lines(github: Client, pr: PRRef, py_files: list[str]) -> dict[str, list[int]]:
    data = await _read(github, "get_diff", pr)
    diff = data.get("diff") if isinstance(data, dict) else None
    if not isinstance(diff, str):
        raise _unexpected("get_diff", pr)
    if len(diff) > MAX_DIFF_CHARS:
        raise FetchPRError(f"{pr.full_name}#{pr.number} diff is too large ({len(diff)} characters, limit {MAX_DIFF_CHARS})")
    try:
        lines = changed_lines(diff)
    except DiffParseError as exc:
        raise FetchPRError(f"Could not parse the diff of {pr.full_name}#{pr.number}: {exc}") from exc
    return {name: lines.get(name, []) for name in py_files}


async def _ci_status(github: Client, pr: PRRef) -> CIStatus:
    runs: list[dict[str, Any]] = []
    for page in range(1, MAX_CHECK_PAGES + 1):
        data = await _read(github, "get_check_runs", pr, page=page, perPage=PER_PAGE)
        try:
            batch, total = data["check_runs"], data["total_count"]
            runs.extend(batch)
            status = None if len(runs) < total and len(batch) == PER_PAGE else ci_status(runs)
        except (KeyError, TypeError) as exc:
            raise _unexpected("get_check_runs", pr) from exc
        if status is not None:
            return status
    raise FetchPRError(f"{pr.full_name}#{pr.number} has more than {MAX_CHECK_PAGES * PER_PAGE} check runs")


async def fetch_pr(state: ReviewState, github: Client) -> dict[str, Any]:
    """Return the state update: pr_info, changed_files (.py only) and changed_lines (new-file side)."""
    pr = state["pr"]
    data = await _get(github, pr)
    py_files = _python_files(await _all_files(github, pr), pr)
    lines = await _changed_lines(github, pr, py_files)
    info = _pr_info(data, await _ci_status(github, pr), pr)
    logger.info("Fetched %s#%d: %d Python files, CI %s", pr.full_name, pr.number, len(py_files), info.ci_status)
    return {"pr_info": info, "changed_files": py_files, "changed_lines": lines}
