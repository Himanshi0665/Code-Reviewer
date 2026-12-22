"""3.5: reviewer/mcp_clients.py. Offline: the GitHub server itself is checked by the demo, not here."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client

from analysis_server import server
from reviewer import mcp_clients
from reviewer.config import ConfigError, Settings, load_settings
from reviewer.mcp_clients import (
    GITHUB_SERVER_ARGS,
    MCPConnectionError,
    MCPToolError,
    analysis_server_params,
    call_tool,
    github_server_params,
    open_analysis_server,
    open_servers,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)


@pytest.fixture
def github_settings(monkeypatch):
    monkeypatch.setenv("GITHUB_READ_TOKEN", "github_pat_TESTONLY")
    monkeypatch.setenv("GITHUB_MCP_SERVER_PATH", "C:/tools/github-mcp-server.exe")
    return load_settings(env_file=None)


# --- server parameters ---------------------------------------------------------------------------------


def test_analysis_params_use_our_python_and_an_absolute_workspace(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    params = analysis_server_params(Path("workspace"))

    assert params.command == sys.executable
    assert params.args == ["-m", "analysis_server.server"]
    assert set(params.env) == {"WORKSPACE_DIR", "LOG_LEVEL"}  # nothing else, no tokens
    assert Path(params.env["WORKSPACE_DIR"]).is_absolute()
    assert Path(params.env["WORKSPACE_DIR"]) == (tmp_path / "workspace").resolve()


def test_github_params(github_settings):
    params = github_server_params(github_settings)

    assert params.command == str(Path("C:/tools/github-mcp-server.exe"))
    assert params.args == GITHUB_SERVER_ARGS == ["stdio", "--read-only", "--tools", "pull_request_read"]
    assert params.env == {"GITHUB_PERSONAL_ACCESS_TOKEN": "github_pat_TESTONLY"}  # only the token


@pytest.mark.parametrize("missing", ["GITHUB_READ_TOKEN", "GITHUB_MCP_SERVER_PATH"])
def test_github_params_missing_setting(github_settings, monkeypatch, missing):
    monkeypatch.delenv(missing)

    with pytest.raises(ConfigError, match=f"Missing required setting: {missing}"):
        github_server_params(load_settings(env_file=None))


@pytest.mark.anyio
async def test_open_servers_checks_config_before_starting_anything(monkeypatch):
    monkeypatch.setenv("GITHUB_READ_TOKEN", "github_pat_TESTONLY")  # no GITHUB_MCP_SERVER_PATH
    with pytest.raises(ConfigError, match="GITHUB_MCP_SERVER_PATH"):
        async with open_servers(load_settings(env_file=None)):
            pass


# --- call_tool -------------------------------------------------------------------------------------------


@pytest.fixture
def sample_ws(monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(FIXTURES.resolve()))


@pytest.mark.anyio
async def test_call_tool_returns_structured_content(sample_ws):
    async with Client(server.mcp) as client:
        result = await call_tool(client, "run_security_scan", {"repo_dir": "sample_project", "files": ["db.py"]})

    assert isinstance(result, dict)
    assert [(i["test_id"], i["line"]) for i in result["issues"]] == [("B608", 8)]


@pytest.mark.anyio
async def test_call_tool_error_raises_with_the_servers_message(sample_ws):
    async with Client(server.mcp) as client:
        with pytest.raises(MCPToolError) as info:
            await call_tool(client, "read_code", {"repo_dir": "sample_project", "file": "nope.py"})

    assert str(info.value) == "read_code failed: Error executing tool read_code: File not found: 'nope.py'"


class FakeClient:
    """Returns a fixed result, like a server that sends only a text block (GitHub's server does)."""

    def __init__(self, text, is_error=False):
        self.result = SimpleNamespace(
            is_error=is_error, structured_content=None, content=[SimpleNamespace(type="text", text=text)]
        )

    async def call_tool(self, name, arguments, read_timeout_seconds=None):
        self.timeout = read_timeout_seconds
        return self.result


@pytest.mark.anyio
async def test_call_tool_parses_json_text():
    client = FakeClient('[{"filename": "shop/catalog.py", "additions": 8}]')

    assert await call_tool(client, "pull_request_read", {}) == [{"filename": "shop/catalog.py", "additions": 8}]
    assert client.timeout == mcp_clients.CALL_TIMEOUT_SECONDS == 120.0


@pytest.mark.anyio
async def test_call_tool_returns_plain_text_when_not_json():
    assert await call_tool(FakeClient("diff --git a/x b/x"), "pull_request_read", {}) == "diff --git a/x b/x"


# --- real stdio ------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_analysis_server_over_real_stdio():
    async with open_analysis_server(FIXTURES) as client:
        tools = await mcp_clients.tool_names(client)
        result = await call_tool(client, "read_code", {
            "repo_dir": "sample_project", "file": "db.py", "start_line": 6, "end_line": 6,
        })

    assert len(tools) == 6 and "run_security_scan" in tools
    assert result["content"].startswith("def find_user")


@pytest.mark.anyio
async def test_server_that_cannot_start_gives_clear_error(github_settings, monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_MCP_SERVER_PATH", str(tmp_path / "missing-server.exe"))

    with pytest.raises(MCPConnectionError, match=r"^Could not start the github MCP server\. Check GITHUB_MCP_SERVER_PATH in \.env \(see docs/github_server\.md\)\.$") as info:
        async with open_servers(load_settings(env_file=None), workspace_dir=FIXTURES):
            pass

    assert "github_pat_TESTONLY" not in str(info.value)


@pytest.mark.anyio
async def test_tool_error_inside_a_real_stdio_session_is_not_wrapped():
    # 4.2: over real stdio, the session's task group wrapped this in ExceptionGroups.
    with pytest.raises(MCPToolError, match="File not found: 'nope.py'"):
        async with open_analysis_server(FIXTURES) as client:
            await call_tool(client, "read_code", {"repo_dir": "sample_project", "file": "nope.py"})


@pytest.mark.anyio
async def test_any_single_error_inside_open_servers_is_not_wrapped(github_settings, monkeypatch):
    # A working server stands in for GitHub's (no binary or network needed).
    monkeypatch.setattr(mcp_clients, "github_server_params", lambda s: analysis_server_params(FIXTURES))

    with pytest.raises(ValueError, match="^boom$"):
        async with open_servers(github_settings, workspace_dir=FIXTURES):
            raise ValueError("boom")


@pytest.mark.anyio
async def test_second_server_failing_to_start_is_not_wrapped(github_settings, monkeypatch):
    monkeypatch.setattr(mcp_clients, "github_server_params", lambda s: analysis_server_params(FIXTURES))
    monkeypatch.setattr(mcp_clients, "analysis_server_params", lambda ws: mcp_clients.StdioServerParameters(
        command=sys.executable, args=["-m", "analysis_server.server"], env={"WORKSPACE_DIR": "relative"}))

    with pytest.raises(MCPConnectionError, match=r"^Could not start the code-analysis MCP server\. Check that the project is installed \(uv sync\) and WORKSPACE_DIR\.$"):
        async with open_servers(github_settings, workspace_dir=FIXTURES):
            pass


def test_several_errors_stay_grouped():
    group = ExceptionGroup("two", [ValueError("a"), KeyError("b")])

    async def run():
        async with mcp_clients._unwrap_single_error():
            raise group

    with pytest.raises(ExceptionGroup) as info:
        asyncio.run(run())
    assert info.value is group


@pytest.mark.anyio
async def test_server_that_exits_at_once_gives_clear_error(monkeypatch):
    # Our analysis server exits with code 1 when WORKSPACE_DIR is not absolute/valid (2.1).
    monkeypatch.setattr(mcp_clients, "analysis_server_params", lambda ws: mcp_clients.StdioServerParameters(
        command=sys.executable, args=["-m", "analysis_server.server"], env={"WORKSPACE_DIR": "relative"}))

    with pytest.raises(MCPConnectionError, match=r"^Could not start the code-analysis MCP server\. Check that the project is installed \(uv sync\) and WORKSPACE_DIR\.$"):
        async with open_analysis_server(FIXTURES):
            pass


# --- 4.6: a server that stops responding during a call -------------------------------------------------------

FLAKY_SERVER = FIXTURES / "flaky_server.py"


def flaky_params(ws=None):
    return mcp_clients.StdioServerParameters(command=sys.executable, args=[str(FLAKY_SERVER)])


@pytest.mark.anyio
async def test_server_that_dies_mid_call_gives_one_clear_error(monkeypatch):
    monkeypatch.setattr(mcp_clients, "analysis_server_params", flaky_params)

    with pytest.raises(MCPConnectionError) as info:
        async with open_analysis_server(FIXTURES) as client:
            await call_tool(client, "die", {})

    assert str(info.value) == "die failed: the MCP server stopped responding (Connection closed)"


@pytest.mark.anyio
async def test_server_that_hangs_gives_one_clear_error(monkeypatch):
    monkeypatch.setattr(mcp_clients, "analysis_server_params", flaky_params)
    monkeypatch.setattr(mcp_clients, "CALL_TIMEOUT_SECONDS", 1.0)

    with pytest.raises(MCPConnectionError) as info:
        async with open_analysis_server(FIXTURES) as client:
            await call_tool(client, "hang", {})

    assert str(info.value) == "hang failed: the MCP server stopped responding (Request 'tools/call' timed out)"


@pytest.mark.anyio
async def test_protocol_error_from_the_server_is_a_tool_error():
    class Refusing:
        async def call_tool(self, name, arguments, read_timeout_seconds=None):
            raise mcp_clients.MCPError(code=mcp_clients.mcp_types.INVALID_PARAMS, message="bad pullNumber")

    with pytest.raises(MCPToolError, match="^pull_request_read failed: bad pullNumber$"):
        await call_tool(Refusing(), "pull_request_read", {})
