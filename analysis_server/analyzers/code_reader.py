"""read_code: read a range of lines from a file inside a repository in the workspace."""

import logging
from pathlib import Path

from analysis_server.errors import AnalysisError
from analysis_server.path_safety import resolve_file, resolve_repo_dir
from analysis_server.schemas import ReadCodeResult

logger = logging.getLogger(__name__)

MAX_LINES = 200  # most lines returned by one call; larger ranges are cut
MAX_FILE_BYTES = 1_000_000  # larger files are refused


def read_code(
    workspace: Path,
    repo_dir: str,
    file: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> ReadCodeResult:
    """Return lines start_line..end_line (1-based, both included) of `file`.

    end_line=None means "as far as the max-lines limit allows".
    A range longer than MAX_LINES is cut, with truncated=True, so the caller can
    ask for the next part. Raises AnalysisError for bad input, missing or
    non-text files, and files over MAX_FILE_BYTES.
    """
    if start_line < 1:
        raise AnalysisError(f"start_line must be 1 or more, got {start_line}")
    if end_line is not None and end_line < start_line:
        raise AnalysisError(f"end_line ({end_line}) must not be before start_line ({start_line})")

    repo = resolve_repo_dir(workspace, repo_dir)
    path = resolve_file(repo, file)  # the checked real path; we open this, not `file`

    if path.stat().st_size > MAX_FILE_BYTES:
        raise AnalysisError(f"File is larger than {MAX_FILE_BYTES} bytes: '{file}'")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise AnalysisError(f"File is not UTF-8 text: '{file}'") from None

    lines = text.splitlines(keepends=True)
    total = len(lines)

    if total == 0:
        if start_line != 1:
            raise AnalysisError(f"start_line {start_line} is past the end of '{file}' (0 lines)")
        return ReadCodeResult(
            file=file, start_line=1, end_line=0, total_lines=0, content="", truncated=False
        )
    if start_line > total:
        raise AnalysisError(f"start_line {start_line} is past the end of '{file}' ({total} lines)")

    wanted_end = min(end_line if end_line is not None else total, total)
    last = min(wanted_end, start_line + MAX_LINES - 1)
    truncated = last < wanted_end

    # Log the request, never the file contents (reviewed code may contain secrets).
    logger.debug("read_code %s lines %d-%d of %d", file, start_line, last, total)
    return ReadCodeResult(
        file=file,
        start_line=start_line,
        end_line=last,
        total_lines=total,
        content="".join(lines[start_line - 1 : last]),
        truncated=truncated,
    )
