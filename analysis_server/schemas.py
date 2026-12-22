"""Pydantic models for analyzer inputs and outputs.

Each analyzer adds its own model when it is built (one sub-phase at a time).
"""

from typing import Literal

from pydantic import BaseModel, Field

Level = Literal["low", "medium", "high", "undefined"]


class ReadCodeResult(BaseModel):
    """Lines read from a file by read_code(). Line numbers start at 1; both ends included."""

    file: str = Field(description="Path relative to the repository, as given by the caller")
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0, description="Last line returned (0 only for an empty file)")
    total_lines: int = Field(ge=0, description="Number of lines in the whole file")
    content: str = Field(description="The text of lines start_line..end_line")
    truncated: bool = Field(description="True if the request was cut to the max-lines limit")


class SecurityIssue(BaseModel):
    """One issue reported by bandit."""

    file: str = Field(description="Path relative to the repository (forward slashes)")
    line: int = Field(ge=1)
    test_id: str = Field(description="Bandit rule ID, e.g. B608")
    test_name: str = Field(description="Bandit rule name, e.g. hardcoded_sql_expressions")
    severity: Level
    confidence: Level
    cwe_id: int | None = Field(default=None, description="CWE number, if bandit gives one")
    message: str
    code: str = Field(description="Bandit's snippet: the issue line and its neighbors, numbered")


class ScanFileError(BaseModel):
    """A file the scanner could not analyze (e.g. a syntax error). Other files are still scanned."""

    file: str
    reason: str


class SecurityScanResult(BaseModel):
    """Result of run_security_scan()."""

    issues: list[SecurityIssue]
    errors: list[ScanFileError]
    truncated: bool = Field(default=False, description="True if a list was cut to the server's result limit")


class LintIssue(BaseModel):
    """One issue reported by ruff."""

    file: str = Field(description="Path relative to the repository (forward slashes)")
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    end_line: int = Field(ge=1)
    code: str = Field(description="Ruff rule code, e.g. F401")
    name: str = Field(description="Ruff rule name, e.g. unused-import")
    message: str
    url: str | None = Field(default=None, description="Rule documentation link")


class LintResult(BaseModel):
    """Result of run_lint()."""

    issues: list[LintIssue]
    errors: list[ScanFileError]
    truncated: bool = Field(default=False, description="True if a list was cut to the server's result limit")


class ChangedFunction(BaseModel):
    """A function (or method) that contains at least one of the given lines."""

    name: str = Field(description="The function's own name, e.g. total")
    qualified_name: str = Field(description="Name with its classes/parent functions, e.g. Cart.total")
    kind: Literal["function", "method"] = Field(description="method = defined directly in a class")
    is_async: bool = Field(description="True for 'async def'")
    start_line: int = Field(ge=1, description="First line, including decorators")
    end_line: int = Field(ge=1)
    changed_lines: list[int] = Field(description="The given lines inside this function (innermost only)")


class ChangedFunctionsResult(BaseModel):
    """Result of get_changed_functions()."""

    file: str = Field(description="Path relative to the repository, as given by the caller")
    functions: list[ChangedFunction] = Field(description="Sorted by start_line")
    lines_outside_functions: list[int] = Field(
        description="Given lines not inside any function (module level or class body)"
    )


class Caller(BaseModel):
    """One place where a function with the given name is called (matched by name only)."""

    file: str = Field(description="Path relative to the repository (forward slashes)")
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    call_type: Literal["direct", "attribute"] = Field(
        description="direct = name(...); attribute = something.name(...), e.g. a method call"
    )
    caller_function: str | None = Field(
        description="Qualified name of the function the call is in; None at module or class level"
    )


class FindCallersResult(BaseModel):
    """Result of find_callers()."""

    function_name: str
    callers: list[Caller] = Field(description="Sorted by file, line, column")
    files_scanned: int
    errors: list[ScanFileError] = Field(description="Files that could not be parsed; others still scanned")
    truncated: bool = Field(description="True if the result is incomplete: the scan stopped at the file limit, or a list was cut to the server's result limit")


class TestReference(BaseModel):
    """One place in a test file that refers to the function (matched by name only)."""

    file: str = Field(description="Path relative to the repository (forward slashes)")
    line: int = Field(ge=1)
    column: int = Field(ge=1)
    kind: Literal["call", "reference", "import"] = Field(
        description="call = name(...) or x.name(...); reference = used without a call; import = from x import name"
    )
    test_function: str | None = Field(
        description="Qualified name of the function the reference is in, e.g. TestCart.test_total; None at module level"
    )


class FindTestsResult(BaseModel):
    """Result of find_tests_for()."""

    function_name: str
    has_tests: bool = Field(description="True if a test file calls or references it (an import alone does not count)")
    references: list[TestReference] = Field(description="Sorted by file, line, column")
    test_files_scanned: int
    errors: list[ScanFileError] = Field(description="Test files that could not be parsed; others still scanned")
    truncated: bool = Field(description="True if the result is incomplete: the scan stopped at the file limit, or a list was cut to the server's result limit")
