"""Code Analysis MCP server: thin MCP tool wrappers around the analyzers (stdio transport).

Run it with:  WORKSPACE_DIR=<absolute path> python -m analysis_server.server

stdout is the MCP protocol channel, so this module never prints. All logs go to stderr.
The server reads only environment variables (WORKSPACE_DIR, LOG_LEVEL), never .env (D3),
and imports nothing from `reviewer`.
"""

import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from analysis_server.analyzers import (
    callers,
    code_reader,
    functions,
    lint,
    security,
    tests_finder,
)
from analysis_server.errors import AnalysisError
from analysis_server.path_safety import get_workspace_dir
from analysis_server.schemas import (
    ChangedFunctionsResult,
    FindCallersResult,
    FindTestsResult,
    LintResult,
    ReadCodeResult,
    SecurityScanResult,
)

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# Parameter types shared by several tools (descriptions become part of each tool's input schema).
RepoDir = Annotated[str, Field(description="Repository folder inside the workspace, e.g. 'sample_project'")]
PyFiles = Annotated[
    list[str], Field(min_length=1, description="Python (.py) file paths relative to repo_dir, e.g. ['db.py']")
]
FunctionName = Annotated[
    str, Field(description="A plain function or method name, e.g. 'fetch_price' (not 'Cart.total')")
]

# Every tool only reads files inside the workspace; nothing outside this machine is contacted.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

mcp = MCPServer(
    "code-analysis",
    instructions=(
        "Read-only static analysis of Python repositories inside the workspace. "
        "repo_dir is a folder inside the workspace; file paths are relative to repo_dir."
    ),
)


@mcp.tool(annotations=READ_ONLY)
def read_code(
    repo_dir: RepoDir,
    file: Annotated[str, Field(description="File path relative to repo_dir, e.g. 'pricing.py'")],
    start_line: Annotated[int, Field(ge=1, description="First line to read (1-based)")] = 1,
    end_line: Annotated[
        int | None, Field(ge=1, description="Last line to read (included); omit to read as far as the limit allows")
    ] = None,
) -> ReadCodeResult:
    """Read lines of a file in a repository in the workspace.

    At most 200 lines are returned per call; if the range was cut, truncated is true
    and you can ask for the next part with a later start_line.
    """
    return _run(code_reader.read_code, repo_dir, file, start_line, end_line)


@mcp.tool(annotations=READ_ONLY)
def run_security_scan(repo_dir: RepoDir, files: PyFiles) -> SecurityScanResult:
    """Find security issues in Python files with bandit (e.g. SQL built from strings, requests without a timeout).

    '# nosec' comments in the code are ignored, so they cannot hide issues. Files that
    cannot be scanned (e.g. syntax errors) are listed in errors; the others are still scanned.
    """
    return _run(security.run_security_scan, repo_dir, files)


@mcp.tool(annotations=READ_ONLY)
def run_lint(repo_dir: RepoDir, files: PyFiles) -> LintResult:
    """Find likely bugs in Python files with ruff (rules F, E4, E7, E9, B; no style rules).

    The repository's own ruff config and '# noqa' comments are ignored. Files with syntax
    errors are listed in errors; the others are still linted.
    """
    return _run(lint.run_lint, repo_dir, files)


@mcp.tool(annotations=READ_ONLY)
def get_changed_functions(
    repo_dir: RepoDir,
    file: Annotated[str, Field(description="Python (.py) file path relative to repo_dir, e.g. 'pricing.py'")],
    lines: Annotated[
        list[Annotated[int, Field(ge=1)]],
        Field(min_length=1, description="Changed line numbers (1-based) in the new version of the file"),
    ],
) -> ChangedFunctionsResult:
    """Map changed line numbers to the functions and methods that contain them.

    Each line goes to the innermost function around it (decorator lines count as part of
    the function). Lines in no function are listed in lines_outside_functions.
    """
    return _run(functions.get_changed_functions, repo_dir, file, lines)


@mcp.tool(annotations=READ_ONLY)
def find_callers(repo_dir: RepoDir, function_name: FunctionName) -> FindCallersResult:
    """Find where a function is called in the repository's .py files: name(...) and x.name(...).

    Matching is by name only, so x.total() matches every method called total; check
    matches with read_code. Venvs, caches and build folders are skipped. At most 2000
    files are scanned; truncated is true if the limit was reached.
    """
    return _run(callers.find_callers, repo_dir, function_name)


@mcp.tool(annotations=READ_ONLY)
def find_tests_for(repo_dir: RepoDir, function_name: FunctionName) -> FindTestsResult:
    """Check whether the repository's test files refer to a function (test_*.py, *_test.py, tests/, test/).

    has_tests is true only for a call or a reference; an import alone does not count.
    Matching is by name only; names inside strings (e.g. mock.patch('...')) are not found.
    """
    return _run(tests_finder.find_tests_for, repo_dir, function_name)


def _run[T](analyzer: Callable[..., T], *args) -> T:
    """Call an analyzer with the workspace; turn AnalysisError into ToolError for the client."""
    try:
        return analyzer(get_workspace_dir(), *args)
    except AnalysisError as error:
        # Our messages never contain resolved paths or file contents, so they are safe to return.
        raise ToolError(str(error)) from None


def main() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    # force=True replaces the stderr handler MCPServer() added, so each line is logged once.
    logging.basicConfig(
        stream=sys.stderr, level=level if level in LOG_LEVELS else "INFO", format=LOG_FORMAT, force=True
    )
    if level not in LOG_LEVELS:
        logger.error("LOG_LEVEL must be one of %s", ", ".join(LOG_LEVELS))
        sys.exit(1)

    raw = os.environ.get("WORKSPACE_DIR", "")
    if not raw:
        logger.error("WORKSPACE_DIR is not set. Set it to the absolute path of the workspace folder.")
        sys.exit(1)
    if not Path(raw).is_absolute():
        logger.error("WORKSPACE_DIR must be an absolute path.")
        sys.exit(1)
    try:
        workspace = get_workspace_dir()
    except AnalysisError as error:
        logger.error("WORKSPACE_DIR is not usable: %s", error)
        sys.exit(1)

    logger.info("Code Analysis server starting (stdio); workspace: %s", workspace)
    mcp.run()


if __name__ == "__main__":
    main()
