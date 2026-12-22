"""find_callers: find where a function is called, across a repository.

Uses Python's `ast` module only: files are parsed, never imported or run (D15).
Matching is by name only (no type information), so obj.total() matches every
method called total.
"""

import ast
import keyword
import logging
import time
from pathlib import Path

from analysis_server.analyzers.functions import collect_functions, innermost
from analysis_server.analyzers.repo_files import parse_file, python_files
from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_repo_dir
from analysis_server.schemas import Caller, FindCallersResult, ScanFileError

logger = logging.getLogger(__name__)

SCAN_TIME_LIMIT = 30  # seconds; a walk cannot be cancelled from outside, so it stops itself
MAX_FILES = 2000  # the scan stops here and sets truncated=True


def find_callers(workspace: Path, repo_dir: str, function_name: str) -> FindCallersResult:
    """Return every call of `function_name` in the repository's .py files.

    Finds direct calls `name(...)` and attribute calls `x.name(...)`. Files that
    cannot be parsed go to errors; the other files are still scanned.
    Raises AnalysisError for a bad name or repo_dir.
    """
    if (
        not isinstance(function_name, str)
        or not function_name.isidentifier()
        or keyword.iskeyword(function_name)
    ):
        raise AnalysisError(f"function_name must be a plain Python name, got {function_name!r}")
    repo = resolve_repo_dir(workspace, repo_dir)

    callers: list[Caller] = []
    errors: list[ScanFileError] = []
    scanned = 0
    truncated = False
    deadline = time.monotonic() + SCAN_TIME_LIMIT
    for path in python_files(repo):
        if time.monotonic() > deadline:
            raise AnalysisError(
                f"find_callers stopped after {SCAN_TIME_LIMIT}s ({scanned} files scanned); "
                "the repository is too large to search in time"
            )
        if scanned == MAX_FILES:
            truncated = True
            break
        scanned += 1
        relative = path.relative_to(repo).as_posix()
        tree, reason = parse_file(path)
        if tree is None:
            errors.append(ScanFileError(file=relative, reason=reason))
            continue
        callers.extend(_calls_in(tree, relative, function_name))

    callers.sort(key=lambda c: (c.file, c.line, c.column))
    logger.debug(
        "find_callers %s: %d files, %d calls, %d errors", function_name, scanned, len(callers), len(errors)
    )
    return FindCallersResult(
        function_name=function_name,
        callers=callers,
        files_scanned=scanned,
        errors=errors,
        truncated=truncated,
    )


def _calls_in(tree: ast.Module, file: str, function_name: str) -> list[Caller]:
    functions = collect_functions(tree)
    found: list[Caller] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == function_name:
            call_type = "direct"
        elif isinstance(func, ast.Attribute) and func.attr == function_name:
            call_type = "attribute"
        else:
            continue
        around = innermost(functions, node.lineno)
        found.append(
            Caller(
                file=file,
                line=node.lineno,
                column=node.col_offset + 1,
                call_type=call_type,
                caller_function=around.qualified_name if around else None,
            )
        )
    return found
