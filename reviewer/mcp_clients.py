"""MCP clients for the reviewer: GitHub's official server and our Code Analysis server.

Both servers run as stdio subprocesses through the MCP SDK's `Client` (3.5). A stdio child does
not inherit our environment: it gets the SDK's small allow-list (PATH, SYSTEMROOT, ...) plus the
`env` we pass. So each server receives only what it needs: the GitHub token never reaches the
analysis server, and the analysis server never sees `.env`.

Security: `StdioServerParameters` shows its `env` (with the token) in its repr, so this module
never logs or prints those objects. Error messages name the server, nothing more.

Demo (3.5): `uv run python -m reviewer.mcp_clients`
"""

import asyncio
import json
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import Client, MCPError, StdioServerParameters
from mcp import types as mcp_types

from reviewer.config import Settings, load_settings

logger = logging.getLogger(__name__)

# Same flags as the Claude Code registration (3.2): read-only, one tool only.
GITHUB_SERVER_ARGS = ["stdio", "--read-only", "--tools", "pull_request_read"]
CALL_TIMEOUT_SECONDS = 120.0  # per tool call; bandit/ruff stop at 60 s, repo walks at 30 s
ANALYSIS_LOG_LEVEL = "WARNING"  # the analysis server's stderr logs; INFO adds a line per call


class MCPConnectionError(Exception):
    """An MCP server could not be started or reached."""


class MCPToolError(Exception):
    """A tool call returned an error result (isError: true)."""


def analysis_server_params(workspace_dir: Path, log_level: str = ANALYSIS_LOG_LEVEL) -> StdioServerParameters:
    """Start our Code Analysis server with the same Python (venv) as the reviewer.

    The server requires an absolute WORKSPACE_DIR (2.1), so a relative one is resolved here.
    """
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "analysis_server.server"],
        env={"WORKSPACE_DIR": str(Path(workspace_dir).resolve()), "LOG_LEVEL": log_level},
    )


def github_server_params(settings: Settings) -> StdioServerParameters:
    """Start GitHub's official MCP server (pinned binary) in read-only mode with the read token."""
    binary = settings.require("GITHUB_MCP_SERVER_PATH")
    token = settings.require("GITHUB_READ_TOKEN")
    return StdioServerParameters(
        command=str(binary),
        args=list(GITHUB_SERVER_ARGS),
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": token.get_secret_value()},
    )


@dataclass(frozen=True)
class Servers:
    github: Client
    analysis: Client


# What a failed start raises (found by experiment, 3.5): a missing binary -> OSError (FileNotFoundError);
# a server that exits at once (e.g. bad config) -> ExceptionGroup(s) around MCPError("Connection closed").
STARTUP_ERRORS = (OSError, MCPError)

# What to check when a server does not start (4.6).
STARTUP_HINTS = {
    "github": "Check GITHUB_MCP_SERVER_PATH in .env (see docs/github_server.md).",
    "code-analysis": "Check that the project is installed (uv sync) and WORKSPACE_DIR.",
}

# MCPError codes that mean the server is gone, not that it refused the call (4.6; found by experiment: a server
# that exits mid-call gives "Connection closed", one that hangs past the timeout "Request 'tools/call' timed out").
LOST_SERVER_CODES = frozenset({mcp_types.CONNECTION_CLOSED, mcp_types.REQUEST_TIMEOUT})


def _startup_failed(name: str, exc: BaseException) -> MCPConnectionError:
    # The cause can include the command line; keep it out of the message, log only its type.
    logger.error("Could not start the %s MCP server (%s)", name, type(exc).__name__)
    return MCPConnectionError(f"Could not start the {name} MCP server. {STARTUP_HINTS.get(name, '')}".strip())


async def _connect(stack: AsyncExitStack, name: str, params: StdioServerParameters) -> Client:
    try:
        return await stack.enter_async_context(Client(params, read_timeout_seconds=CALL_TIMEOUT_SECONDS))
    except STARTUP_ERRORS as exc:
        raise _startup_failed(name, exc) from None
    except ExceptionGroup as group:
        _, other = group.split(STARTUP_ERRORS)
        if other is not None:
            raise  # something unexpected (e.g. a bug): do not hide it as "could not start"
        raise _startup_failed(name, group) from None


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for sub in error.exceptions for leaf in _leaves(sub)]
    return [error]


@asynccontextmanager
async def _unwrap_single_error() -> AsyncIterator[None]:
    """Re-raise a lone error from the sessions' task groups as itself.

    Found in 4.2: over real stdio, an error raised while a session is open (our MCPToolError in a
    node, or the second server failing to start) reaches the caller wrapped in (nested)
    ExceptionGroups by the session's task group. One error is re-raised as itself; several stay
    grouped, so nothing is lost.
    """
    try:
        yield
    except BaseExceptionGroup as group:
        leaves = _leaves(group)
        if len(leaves) != 1:
            raise
        raise leaves[0] from None


@asynccontextmanager
async def open_analysis_server(workspace_dir: Path) -> AsyncIterator[Client]:
    """One session with the Code Analysis server, open for the whole `async with` block."""
    async with _unwrap_single_error(), AsyncExitStack() as stack:
        yield await _connect(stack, "code-analysis", analysis_server_params(workspace_dir))


@asynccontextmanager
async def open_servers(settings: Settings, workspace_dir: Path | None = None) -> AsyncIterator[Servers]:
    """Start both servers (one session each, kept open) and close them at the end of the block.

    `workspace_dir` defaults to `settings.workspace_dir` (where PR checkouts are cloned).
    """
    github_params = github_server_params(settings)  # config errors first, before starting anything
    workspace = workspace_dir if workspace_dir is not None else settings.workspace_dir
    async with _unwrap_single_error(), AsyncExitStack() as stack:
        github = await _connect(stack, "github", github_params)
        analysis = await _connect(stack, "code-analysis", analysis_server_params(workspace))
        yield Servers(github=github, analysis=analysis)


def _text(result: Any) -> str:
    return "".join(block.text for block in result.content if block.type == "text")


async def call_tool(client: Client, name: str, arguments: dict[str, Any]) -> Any:
    """Call a tool and return its result as data.

    Prefers `structured_content` (compact JSON, what our size guard measures, 2.5). Falls back to
    the text block parsed as JSON (GitHub's server returns JSON text), then to the plain text.
    Raises MCPToolError with the server's message if the result is an error, and MCPConnectionError if the
    server stopped responding (it exited, or did not answer within the timeout).
    """
    try:
        result = await client.call_tool(name, arguments, read_timeout_seconds=CALL_TIMEOUT_SECONDS)
    except MCPError as exc:
        if exc.code in LOST_SERVER_CODES:
            raise MCPConnectionError(f"{name} failed: the MCP server stopped responding ({exc})") from None
        raise MCPToolError(f"{name} failed: {exc}") from None  # a protocol-level refusal of the call
    if result.is_error:
        raise MCPToolError(f"{name} failed: {_text(result)}")
    if result.structured_content is not None:
        return result.structured_content
    text = _text(result)
    try:
        return json.loads(text)
    except ValueError:
        return text


async def tool_names(client: Client) -> list[str]:
    return sorted(tool.name for tool in (await client.list_tools()).tools)


# --- 3.5 demo -----------------------------------------------------------------------------------

DEMO_REPO = ("Himanshi0665", "demo-repo")
DEMO_PR = 1
SAMPLE_WORKSPACE = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


async def demo() -> None:
    settings = load_settings()
    async with open_servers(settings, workspace_dir=SAMPLE_WORKSPACE) as servers:
        print("GitHub server tools:", ", ".join(await tool_names(servers.github)))
        print("Code Analysis server tools:", ", ".join(await tool_names(servers.analysis)))

        owner, repo = DEMO_REPO
        files = await call_tool(servers.github, "pull_request_read", {
            "method": "get_files", "owner": owner, "repo": repo, "pullNumber": DEMO_PR,
        })
        print(f"\n{owner}/{repo} PR #{DEMO_PR}: {len(files)} changed files")
        for f in files:
            print(f"  {f['filename']}  {f['status']}  +{f.get('additions', 0)} -{f.get('deletions', 0)}")

        scan = await call_tool(servers.analysis, "run_security_scan", {
            "repo_dir": "sample_project", "files": ["db.py", "client.py"],
        })
        print(f"\nBandit on sample_project (db.py, client.py): {len(scan['issues'])} issues")
        for issue in scan["issues"]:
            print(f"  {issue['file']}:{issue['line']}  {issue['test_id']}  "
                  f"{issue['severity']}/{issue['confidence']}  {issue['message']}")


def main() -> None:
    from reviewer.logging_setup import setup_logging

    setup_logging("WARNING")
    asyncio.run(demo())


if __name__ == "__main__":
    main()
