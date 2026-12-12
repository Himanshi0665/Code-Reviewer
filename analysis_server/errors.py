"""Errors raised by the analyzers.

Messages are safe to show to an MCP client (and so to an LLM): they repeat only
the path the caller gave, never a resolved real path or file contents.
"""


class AnalysisError(Exception):
    """Base class for every analyzer error (bad input, missing file, limits)."""


class PathSafetyError(AnalysisError):
    """A path is unsafe: outside the workspace or repository, or a blocked location."""
