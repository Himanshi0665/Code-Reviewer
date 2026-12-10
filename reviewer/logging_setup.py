"""One shared logging setup: logs go to stderr only, and credentials are redacted.

stderr, never stdout: in the MCP server, stdout is the MCP message channel,
so a single log line on stdout would break the protocol.

Each module gets its own logger with `logger = logging.getLogger(__name__)`.
Entry points (CLI, MCP server) call `setup_logging()` once at startup.
"""

import logging
import re
import sys

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
REDACTED = "[REDACTED]"

# (pattern, replacement). Applied in order to the final text of every log line.
REDACTION_RULES: list[tuple[re.Pattern[str], str]] = [
    # GitHub tokens. Prefixes from GitHub's "token formats" docs. The new
    # ghs_ installation token format contains a JWT, so allow "." and "-".
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_.\-]+"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"), REDACTED),
    # Groq API keys
    (re.compile(r"\bgsk_[A-Za-z0-9]+"), REDACTED),
    # Google / Gemini API keys
    (re.compile(r"\bAIza[A-Za-z0-9_\-]+"), REDACTED),
    # "Bearer <token>", e.g. in an Authorization header
    (re.compile(r"\b(Bearer)\s+[^\s'\",]+", re.IGNORECASE), rf"\1 {REDACTED}"),
    # Credentials inside a URL: https://user:token@host or https://token@host
    (re.compile(r"(://)[^/\s@]+@"), rf"\1{REDACTED}@"),
]

# Marks the handler this module adds, so setup_logging() can replace only its own.
_HANDLER_MARK = "_code_reviewer_handler"


def redact(text: str) -> str:
    """Replace anything that looks like a credential with [REDACTED]."""
    for pattern, replacement in REDACTION_RULES:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    """A normal formatter that redacts the finished line, including tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level: str | int = "INFO") -> None:
    """Send all logs to stderr with the shared format and redaction.

    Safe to call more than once: it replaces only the handler it added before
    and leaves other handlers (e.g. pytest's) alone.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter(LOG_FORMAT, DATE_FORMAT))
    setattr(handler, _HANDLER_MARK, True)

    root.addHandler(handler)
    root.setLevel(level)
