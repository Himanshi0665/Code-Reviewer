"""get_changed_functions: map changed line numbers to the functions that contain them.

Uses Python's `ast` module only: the file is parsed, never imported or run (D15).
"""

import ast
import logging
from dataclasses import dataclass, field
from pathlib import Path

from analysis_server.analyzers.code_reader import MAX_FILE_BYTES
from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_file, resolve_repo_dir
from analysis_server.schemas import ChangedFunction, ChangedFunctionsResult

logger = logging.getLogger(__name__)

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass
class _Function:
    node: FunctionNode
    qualified_name: str
    is_method: bool
    start_line: int
    end_line: int
    changed_lines: list[int] = field(default_factory=list)


def get_changed_functions(
    workspace: Path, repo_dir: str, file: str, lines: list[int]
) -> ChangedFunctionsResult:
    """Return the functions of `file` that contain any of `lines` (1-based).

    Each line belongs to the innermost function around it. A function's range
    starts at its first decorator. Lines in no function (module level, class
    body) go to lines_outside_functions. Raises AnalysisError for bad input,
    a syntax error, or a file too complex to parse.
    """
    wanted = _check_lines(lines)
    if not file.lower().endswith(".py"):
        raise AnalysisError(f"Only Python (.py) files can be analyzed: '{file}'")

    repo = resolve_repo_dir(workspace, repo_dir)
    path = resolve_file(repo, file)  # the checked real path; we read this, not `file`

    if path.stat().st_size > MAX_FILE_BYTES:
        raise AnalysisError(f"File is larger than {MAX_FILE_BYTES} bytes: '{file}'")
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AnalysisError(f"File is not UTF-8 text: '{file}'") from None

    total = _count_lines(text)
    if wanted[-1] > total:
        raise AnalysisError(f"Line {wanted[-1]} is past the end of '{file}' ({total} lines)")

    tree = _parse(text, file)
    functions = _collect_functions(tree)

    outside: list[int] = []
    for line in wanted:
        inner = _innermost(functions, line)
        if inner is None:
            outside.append(line)
        else:
            inner.changed_lines.append(line)

    found = sorted((f for f in functions if f.changed_lines), key=lambda f: f.start_line)
    logger.debug("get_changed_functions %s: %d lines -> %d functions", file, len(wanted), len(found))
    return ChangedFunctionsResult(
        file=file,
        functions=[
            ChangedFunction(
                name=f.node.name,
                qualified_name=f.qualified_name,
                kind="method" if f.is_method else "function",
                is_async=isinstance(f.node, ast.AsyncFunctionDef),
                start_line=f.start_line,
                end_line=f.end_line,
                changed_lines=f.changed_lines,
            )
            for f in found
        ],
        lines_outside_functions=outside,
    )


def _check_lines(lines: list[int]) -> list[int]:
    """Lines must be a non-empty list of numbers >= 1. Returns them sorted, without duplicates."""
    if not lines:
        raise AnalysisError("lines must contain at least one line number")
    for line in lines:
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            raise AnalysisError(f"Line numbers must be whole numbers of 1 or more, got {line!r}")
    return sorted(set(lines))


def _count_lines(text: str) -> int:
    """Count lines the way Python's parser does (only \\n, \\r\\n and \\r end a line)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return 0
    return normalized.count("\n") + (0 if normalized.endswith("\n") else 1)


def _parse(text: str, file: str) -> ast.Module:
    try:
        return ast.parse(text, filename=file)
    except SyntaxError as error:  # also IndentationError and null bytes
        where = f" at line {error.lineno}" if error.lineno else ""
        raise AnalysisError(f"Syntax error in '{file}'{where}: {error.msg}") from None
    except (RecursionError, MemoryError):
        raise AnalysisError(f"File is too deeply nested to analyze: '{file}'") from None


def _collect_functions(tree: ast.Module) -> list[_Function]:
    """Every def / async def, with its qualified name. Iterative, so deep code cannot overflow."""
    functions: list[_Function] = []
    stack: list[tuple[ast.AST, str, bool]] = [(tree, "", False)]  # (node, name prefix, parent is class)
    while stack:
        node, prefix, in_class = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{child.name}"
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                functions.append(
                    _Function(child, name, in_class, start, child.end_lineno or child.lineno)
                )
                stack.append((child, f"{name}.", False))
            elif isinstance(child, ast.ClassDef):
                stack.append((child, f"{prefix}{child.name}.", True))
            else:
                stack.append((child, prefix, in_class))  # e.g. a def inside an if in a class
    return functions


def _innermost(functions: list[_Function], line: int) -> _Function | None:
    """The smallest function whose range contains `line` (ranges are nested or separate)."""
    around = [f for f in functions if f.start_line <= line <= f.end_line]
    return min(around, key=lambda f: f.end_line - f.start_line, default=None)
