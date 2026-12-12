"""find_callers: find where a function is called, across a repository.

Uses Python's `ast` module only: files are parsed, never imported or run (D15).
Matching is by name only (no type information), so obj.total() matches every
method called total.
"""

import ast
import keyword
import logging
import os
from pathlib import Path

from analysis_server.analyzers.code_reader import MAX_FILE_BYTES
from analysis_server.analyzers.functions import collect_functions, innermost
from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_repo_dir
from analysis_server.schemas import Caller, FindCallersResult, ScanFileError

logger = logging.getLogger(__name__)

MAX_FILES = 2000  # the scan stops here and sets truncated=True
# Folders never scanned (plus any folder starting with "." and any folder holding pyvenv.cfg).
SKIP_DIR_NAMES = frozenset(
    {"__pycache__", "venv", "env", "node_modules", "build", "dist", "site-packages", "workspace"}
)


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
    for path in _python_files(repo):
        if scanned == MAX_FILES:
            truncated = True
            break
        scanned += 1
        relative = path.relative_to(repo).as_posix()
        tree, reason = _parse_file(path)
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


def _python_files(repo: Path):
    """Yield the real path of each .py file in the repo, in a stable order.

    Never enters a linked folder: os.walk(followlinks=False) still walks into
    Windows junctions, so symlinks and junctions are removed from the walk by hand.
    Linked files are skipped, and every file is checked to be inside the repo.
    """
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not _skip_dir(here / d))
        for name in sorted(filenames):
            if not name.lower().endswith(".py"):
                continue
            path = here / name
            if path.is_symlink() or path.is_junction():
                continue
            try:
                real = path.resolve(strict=True)
            except OSError:
                continue
            if real.is_relative_to(repo) and real.is_file():
                yield real


def _skip_dir(path: Path) -> bool:
    name = path.name
    return (
        name.startswith(".")
        or name.lower() in SKIP_DIR_NAMES
        or path.is_symlink()
        or path.is_junction()
        or (path / "pyvenv.cfg").exists()
    )


def _parse_file(path: Path) -> tuple[ast.Module | None, str]:
    """Return (tree, "") or (None, reason). Never raises for a bad file."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None, f"file is larger than {MAX_FILE_BYTES} bytes"
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "file is not UTF-8 text"
    except OSError:
        return None, "file could not be read"
    try:
        return ast.parse(text), ""
    except SyntaxError as error:  # also IndentationError and null bytes
        where = f" at line {error.lineno}" if error.lineno else ""
        return None, f"syntax error{where}: {error.msg}"
    except (RecursionError, MemoryError):
        return None, "file is too deeply nested to analyze"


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
