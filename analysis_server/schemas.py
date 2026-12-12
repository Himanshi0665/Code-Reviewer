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
