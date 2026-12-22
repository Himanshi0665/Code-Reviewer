"""A tiny MCP server for tests only (4.6): tools that make the server die, hang, or report its process id.

Run over real stdio by tests/test_mcp_clients.py and tests/test_graph.py. Never part of the reviewer.
"""

import os
import time

from mcp.server import MCPServer

mcp = MCPServer("flaky")


@mcp.tool()
def die() -> str:
    """Exit the server process in the middle of a call."""
    os._exit(3)


@mcp.tool()
def hang() -> str:
    """Never answer in time."""
    time.sleep(60)
    return "too late"


@mcp.tool()
def pid() -> int:
    """This server's process id."""
    return os.getpid()


if __name__ == "__main__":
    mcp.run()
