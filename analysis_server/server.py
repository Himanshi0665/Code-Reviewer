"""Code Analysis MCP server: thin MCP tool wrappers around the analyzers (stdio transport).

Run it with:  WORKSPACE_DIR=<absolute path> python -m analysis_server.server

stdout is the MCP protocol channel, so this module never prints. All logs go to stderr.
The server reads only environment variables (WORKSPACE_DIR, LOG_LEVEL), never .env (D3),
and imports nothing from `reviewer`.
"""

import logging
import os
import sys
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from analysis_server.analyzers import code_reader
from analysis_server.errors import AnalysisError
from analysis_server.path_safety import get_workspace_dir
from analysis_server.schemas import ReadCodeResult

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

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
    repo_dir: Annotated[str, Field(description="Repository folder inside the workspace, e.g. 'sample_project'")],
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
    try:
        return code_reader.read_code(get_workspace_dir(), repo_dir, file, start_line, end_line)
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
