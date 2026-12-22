from pathlib import Path

import pytest
from pydantic import SecretStr

from reviewer.config import ConfigError, Settings, load_settings

ALL_KEYS = list(Settings.model_fields)  # field names; env var names are the same in upper case


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Remove any real settings from the environment so tests never see real values."""
    for field in ALL_KEYS:
        monkeypatch.delenv(field.upper(), raising=False)


def test_loads_with_no_keys_using_defaults():
    settings = load_settings(env_file=None)

    assert settings.github_read_token is None
    assert settings.github_write_token is None
    assert settings.allowed_repos == []
    assert settings.github_mcp_server_path is None
    assert settings.llm_provider == "groq"
    assert settings.llm_model is None
    assert settings.llm_cache is True
    assert settings.max_agent_rounds == 8
    assert settings.workspace_dir == Path("./workspace")
    assert settings.publish_dry_run is True


def test_reads_values_from_environment(monkeypatch):
    monkeypatch.setenv("GITHUB_READ_TOKEN", "read-secret")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("MAX_AGENT_ROUNDS", "3")
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")

    settings = load_settings(env_file=None)

    assert settings.github_read_token.get_secret_value() == "read-secret"
    assert settings.llm_provider == "gemini"
    assert settings.max_agent_rounds == 3
    assert settings.publish_dry_run is False


def test_reads_env_file_and_empty_values_use_defaults(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_MODEL=some-model\nGITHUB_READ_TOKEN=\nMAX_AGENT_ROUNDS=\n")

    settings = load_settings(env_file=env_file)

    assert settings.llm_model == "some-model"
    assert settings.github_read_token is None
    assert settings.max_agent_rounds == 8


def test_allowed_repos_comma_separated(monkeypatch):
    monkeypatch.setenv("ALLOWED_REPOS", "me/demo-repo, other/repo ,")

    settings = load_settings(env_file=None)

    assert settings.allowed_repos == ["me/demo-repo", "other/repo"]


@pytest.mark.parametrize("bad", ["no-slash", "/repo", "owner/", "a/b/c"])
def test_allowed_repos_bad_format_rejected(monkeypatch, bad):
    monkeypatch.setenv("ALLOWED_REPOS", bad)

    with pytest.raises(ConfigError, match="ALLOWED_REPOS") as info:
        load_settings(env_file=None)

    # 4.6: one line, our own wording, and the bad value is not repeated.
    assert str(info.value) == "Invalid settings in .env: ALLOWED_REPOS: each entry must look like owner/repo"


def test_several_invalid_values_are_one_line(monkeypatch):
    monkeypatch.setenv("ALLOWED_REPOS", "secret-looking-value")
    monkeypatch.setenv("MAX_AGENT_ROUNDS", "0")

    with pytest.raises(ConfigError) as info:
        load_settings(env_file=None)

    message = str(info.value)
    assert "\n" not in message
    assert message.startswith("Invalid settings in .env: ")
    assert "ALLOWED_REPOS: each entry must look like owner/repo; MAX_AGENT_ROUNDS: " in message
    assert "secret-looking-value" not in message and "Value error" not in message


@pytest.mark.parametrize(
    ("key", "value"),
    [("LLM_PROVIDER", "openai"), ("MAX_AGENT_ROUNDS", "0"), ("LLM_CACHE", "maybe")],
)
def test_invalid_values_give_clear_error(monkeypatch, key, value):
    monkeypatch.setenv(key, value)

    with pytest.raises(ConfigError, match=key):
        load_settings(env_file=None)


def test_unknown_key_in_env_file_rejected(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("GITHUB_READ_TOKNE=typo\n")

    with pytest.raises(ConfigError, match="GITHUB_READ_TOKNE"):
        load_settings(env_file=env_file)


def test_require_missing_key_gives_clear_error():
    settings = load_settings(env_file=None)

    with pytest.raises(ConfigError, match=r"Missing required setting: GITHUB_READ_TOKEN \(add it to \.env\)"):
        settings.require("GITHUB_READ_TOKEN")


def test_require_empty_list_counts_as_missing():
    settings = load_settings(env_file=None)

    with pytest.raises(ConfigError, match="ALLOWED_REPOS"):
        settings.require("ALLOWED_REPOS")


def test_require_present_key_returns_value(monkeypatch):
    monkeypatch.setenv("GITHUB_READ_TOKEN", "read-secret")
    monkeypatch.setenv("LLM_MODEL", "some-model")
    settings = load_settings(env_file=None)

    token = settings.require("GITHUB_READ_TOKEN")
    assert isinstance(token, SecretStr)  # stays wrapped until actually used
    assert token.get_secret_value() == "read-secret"
    assert settings.require("LLM_MODEL") == "some-model"


def test_github_mcp_server_path_is_checked_only_when_required(monkeypatch):
    settings = load_settings(env_file=None)  # loads fine without it
    with pytest.raises(ConfigError, match="Missing required setting: GITHUB_MCP_SERVER_PATH"):
        settings.require("GITHUB_MCP_SERVER_PATH")

    monkeypatch.setenv("GITHUB_MCP_SERVER_PATH", "C:/tools/github-mcp-server.exe")
    assert load_settings(env_file=None).require("GITHUB_MCP_SERVER_PATH") == Path("C:/tools/github-mcp-server.exe")


def test_require_unknown_key():
    settings = load_settings(env_file=None)

    with pytest.raises(ConfigError, match="Unknown setting: NOT_A_KEY"):
        settings.require("NOT_A_KEY")


def test_require_llm_api_key_follows_provider(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret")

    groq = load_settings(env_file=None)
    assert groq.require_llm_api_key().get_secret_value() == "groq-secret"

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    gemini = load_settings(env_file=None)
    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        gemini.require_llm_api_key()


def test_secrets_hidden_in_repr_and_errors(monkeypatch):
    monkeypatch.setenv("GITHUB_READ_TOKEN", "read-secret")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret")
    settings = load_settings(env_file=None)

    assert "read-secret" not in repr(settings)
    assert "groq-secret" not in str(settings)

    # An invalid value elsewhere must not leak secrets into the error message.
    monkeypatch.setenv("MAX_AGENT_ROUNDS", "-1")
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "read-secret" not in str(exc_info.value)
    assert "groq-secret" not in str(exc_info.value)
