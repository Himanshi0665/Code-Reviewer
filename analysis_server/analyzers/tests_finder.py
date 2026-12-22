"""find_tests_for: do the repository's test files refer to a function?

Uses Python's `ast` module only: files are parsed, never imported or run (D15).
Matching is by name only, so comments and strings never count. Not found: the
name inside a string, e.g. mock.patch("pricing.apply_discount"), which replaces
the function rather than testing it anyway.
"""

import ast
import keyword
import logging
import time
from pathlib import Path, PurePosixPath

from analysis_server.analyzers.functions import collect_functions, innermost
from analysis_server.analyzers.repo_files import parse_file, python_files
from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_repo_dir
from analysis_server.schemas import FindTestsResult, ScanFileError, TestReference

logger = logging.getLogger(__name__)

SCAN_TIME_LIMIT = 30  # seconds; a walk cannot be cancelled from outside, so it stops itself
MAX_FILES = 2000  # most test files scanned; then the scan stops and sets truncated=True
TEST_DIR_NAMES = frozenset({"tests", "test"})  # spec: tests/; test/ added (approved in 1.6)


def find_tests_for(workspace: Path, repo_dir: str, function_name: str) -> FindTestsResult:
    """Return the references to `function_name` in the repository's test files.

    Test files: test_*.py, *_test.py, and any .py file inside a tests/ or test/
    folder. has_tests is True only for a call or a reference; an import alone
    does not test anything. Raises AnalysisError for a bad name or repo_dir.
    """
    if (
        not isinstance(function_name, str)
        or not function_name.isidentifier()
        or keyword.iskeyword(function_name)
    ):
        raise AnalysisError(f"function_name must be a plain Python name, got {function_name!r}")
    repo = resolve_repo_dir(workspace, repo_dir)

    references: list[TestReference] = []
    errors: list[ScanFileError] = []
    scanned = 0
    truncated = False
    deadline = time.monotonic() + SCAN_TIME_LIMIT
    for path in python_files(repo):
        if time.monotonic() > deadline:
            raise AnalysisError(
                f"find_tests_for stopped after {SCAN_TIME_LIMIT}s ({scanned} files scanned); "
                "the repository is too large to search in time"
            )
        relative = path.relative_to(repo).as_posix()
        if not is_test_file(relative):
            continue
        if scanned == MAX_FILES:
            truncated = True
            break
        scanned += 1
        tree, reason = parse_file(path)
        if tree is None:
            errors.append(ScanFileError(file=relative, reason=reason))
            continue
        references.extend(_references_in(tree, relative, function_name))

    references.sort(key=lambda r: (r.file, r.line, r.column))
    has_tests = any(r.kind != "import" for r in references)
    logger.debug(
        "find_tests_for %s: %d test files, %d references, has_tests=%s",
        function_name, scanned, len(references), has_tests,
    )
    return FindTestsResult(
        function_name=function_name,
        has_tests=has_tests,
        references=references,
        test_files_scanned=scanned,
        errors=errors,
        truncated=truncated,
    )


def is_test_file(relative: str) -> bool:
    """test_*.py, *_test.py, or any .py file inside a tests/ or test/ folder (case-insensitive)."""
    parts = [part.lower() for part in PurePosixPath(relative).parts]
    name = parts[-1]
    if not name.endswith(".py"):
        return False
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or any(folder in TEST_DIR_NAMES for folder in parts[:-1])
    )


def _references_in(tree: ast.Module, file: str, function_name: str) -> list[TestReference]:
    # `from pricing import apply_discount as ad` means ad(...) also tests it.
    names = {function_name}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(a.asname for a in node.names if a.name == function_name and a.asname)

    found: list[tuple[ast.AST, str]] = []
    called: set[int] = set()  # the func nodes of calls, so they are not also counted as references
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_name(node.func, names):
            found.append((node, "call"))
            called.add(id(node.func))
        elif isinstance(node, ast.ImportFrom):
            found.extend((a, "import") for a in node.names if a.name == function_name)
    for node in ast.walk(tree):
        if id(node) not in called and _is_name(node, names) and isinstance(node.ctx, ast.Load):
            found.append((node, "reference"))

    functions = collect_functions(tree)
    results = []
    for node, kind in found:
        around = innermost(functions, node.lineno)
        results.append(
            TestReference(
                file=file,
                line=node.lineno,
                column=node.col_offset + 1,
                kind=kind,
                test_function=around.qualified_name if around else None,
            )
        )
    return results


def _is_name(node: ast.AST, names: set[str]) -> bool:
    """name or something.name"""
    return (isinstance(node, ast.Name) and node.id in names) or (
        isinstance(node, ast.Attribute) and node.attr in names
    )
