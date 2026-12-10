import logging
import subprocess
import sys

import pytest
from pydantic import SecretStr

from reviewer.logging_setup import REDACTED, redact, setup_logging

# Fake credentials in the real formats. None of these are real.
FAKE_SECRETS = {
    "github classic": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "github fine-grained": "github_pat_" + "11ABCDEFG0123456789_abcdefXYZ",
    "github app jwt": "ghs_" + "12345_eyJhbGciOi.eyJzdWIi.c2lnbmF0-dXJl",
    "groq": "gsk_" + "abcDEF1234567890ghiJKL",
    "gemini": "AIza" + "SyA-1234567890abcdefghijklmnopqrs",
}


@pytest.fixture(autouse=True)
def remove_our_handler():
    """After each test, remove our handler so other tests are not affected."""
    yield
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_code_reviewer_handler", False):
            root.removeHandler(handler)
    root.setLevel(logging.WARNING)


def start_logging(level: str = "DEBUG") -> logging.Logger:
    """Call inside the test body, not in a fixture.

    pytest switches sys.stderr to the capsys stream only while the test body
    runs. The handler stores sys.stderr when it is created, so creating it
    during fixture setup would bind it to the wrong (later closed) stream.
    """
    setup_logging(level)
    return logging.getLogger("tests.logging")


def test_logs_go_to_stderr_not_stdout():
    """Run a real separate process, the way the MCP server will run."""
    code = (
        "import logging; from reviewer.logging_setup import setup_logging; "
        "setup_logging(); logging.getLogger('demo').info('hello from the logger')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], check=False, capture_output=True, text=True, timeout=30
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "hello from the logger" in result.stderr


def test_format_has_level_name_and_message(capsys):
    log = start_logging()
    log.warning("something happened")

    err = capsys.readouterr().err
    assert "WARNING tests.logging: something happened" in err


def test_level_filters_lower_messages(capsys):
    log = start_logging("WARNING")
    log.info("too quiet")
    log.warning("loud enough")

    err = capsys.readouterr().err
    assert "too quiet" not in err
    assert "loud enough" in err


def test_calling_setup_twice_adds_one_handler():
    setup_logging("DEBUG")
    setup_logging("DEBUG")

    ours = [h for h in logging.getLogger().handlers if getattr(h, "_code_reviewer_handler", False)]
    assert len(ours) == 1


@pytest.mark.parametrize("name", list(FAKE_SECRETS))
def test_token_formats_redacted(capsys, name):
    log = start_logging()
    secret = FAKE_SECRETS[name]
    log.info("using key %s now", secret)

    err = capsys.readouterr().err
    assert secret not in err
    assert f"using key {REDACTED} now" in err


def test_bearer_token_redacted(capsys):
    log = start_logging()
    log.info("headers: {'Authorization': 'Bearer opaque-token-123'}")

    err = capsys.readouterr().err
    assert "opaque-token-123" not in err
    assert f"'Authorization': 'Bearer {REDACTED}'" in err


def test_url_credentials_redacted(capsys):
    log = start_logging()
    log.error("clone failed: https://x-access-token:s3cret@github.com/me/repo.git")
    log.error("clone failed: https://plaintoken@github.com/me/repo.git")

    err = capsys.readouterr().err
    assert "s3cret" not in err
    assert "plaintoken" not in err
    assert f"https://{REDACTED}@github.com/me/repo.git" in err


def test_secret_inside_traceback_redacted(capsys):
    log = start_logging()
    secret = FAKE_SECRETS["github classic"]
    try:
        raise RuntimeError(f"auth failed with {secret}")
    except RuntimeError:
        log.exception("request failed")

    err = capsys.readouterr().err
    assert "RuntimeError" in err  # the traceback is there...
    assert secret not in err  # ...but the token is not


def test_secretstr_is_masked(capsys):
    log = start_logging()
    log.info("token is %s", SecretStr("any-value-without-known-prefix"))

    err = capsys.readouterr().err
    assert "any-value-without-known-prefix" not in err
    assert "**********" in err


def test_normal_text_is_unchanged():
    text = "Reviewed 3 files in https://github.com/me/demo-repo/pull/7 with ghost_mode=on"
    assert redact(text) == text
