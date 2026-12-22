"""Settings for the code reviewer, loaded from environment variables and `.env`.

Loading never fails because a key is missing: every key has a default.
A feature that needs a key asks for it when it runs, with `require()`,
and gets a clear `ConfigError` if it is not set.
"""

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ConfigError(Exception):
    """A setting is missing or has an invalid value. Never contains secret values."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # "KEY=" in .env counts as not set, so the default is used
        extra="forbid",  # an unknown key in .env (e.g. a typo) is an error
    )

    # GitHub
    github_read_token: SecretStr | None = None
    github_write_token: SecretStr | None = None
    # NoDecode: read "a/b,c/d" as plain text, not JSON; split_repos() splits it.
    allowed_repos: Annotated[list[str], NoDecode] = []
    # Absolute path of GitHub's official MCP server binary (machine-specific; see docs/github_server.md).
    github_mcp_server_path: Path | None = None

    # LLM
    llm_provider: Literal["groq", "gemini"] = "groq"
    llm_model: str | None = None
    groq_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    llm_cache: bool = True
    max_agent_rounds: int = Field(default=8, ge=1)

    # Local files and publishing
    workspace_dir: Path = Path("./workspace")
    publish_dry_run: bool = True

    @field_validator("allowed_repos", mode="before")
    @classmethod
    def split_repos(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("allowed_repos")
    @classmethod
    def check_repo_format(cls, repos: list[str]) -> list[str]:
        for repo in repos:
            owner, slash, name = repo.partition("/")
            if not slash or not owner or not name or "/" in name:
                raise ValueError("each entry must look like owner/repo")  # no value in messages (0.2, 4.6)
        return repos

    def require(self, key: str) -> Any:
        """Return the value of setting `key` (e.g. "GITHUB_READ_TOKEN").

        Raises ConfigError if it is not set. Secret values stay wrapped in
        SecretStr; call .get_secret_value() only where the value is used.
        """
        field = key.lower()
        if field not in type(self).model_fields:
            raise ConfigError(f"Unknown setting: {key}")
        value = getattr(self, field)
        if isinstance(value, SecretStr):
            is_empty = not value.get_secret_value()
        else:
            is_empty = value is None or value == "" or value == []
        if is_empty:
            raise ConfigError(f"Missing required setting: {key.upper()} (add it to .env)")
        return value

    def require_llm_api_key(self) -> SecretStr:
        """Return the API key for the chosen LLM_PROVIDER (Groq key or Gemini key)."""
        return self.require(f"{self.llm_provider.upper()}_API_KEY")


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Load settings. Pass env_file=None to skip reading a .env file (used in tests).

    Raises ConfigError if a value is invalid (wrong type, bad format, unknown key).
    """
    try:
        return Settings(_env_file=env_file)
    except ValidationError as exc:
        # Build the message from the key names and pydantic's reason only.
        # The raw error includes the input values, which could be secrets.
        # One line (4.6), without pydantic's "Value error, " prefix on our own validators' messages.
        problems = [
            f"{'.'.join(str(part) for part in error['loc']).upper()}: {error['msg'].removeprefix('Value error, ')}"
            for error in exc.errors()
        ]
        raise ConfigError("Invalid settings in .env: " + "; ".join(problems)) from None
