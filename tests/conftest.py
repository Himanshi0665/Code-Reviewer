"""Shared test helpers."""

import os
import sys
from pathlib import Path

import pytest

SYMLINK_SKIP_REASON = (
    "This machine cannot create symlinks "
    "(on Windows, turn on Developer Mode or run as administrator)"
)


@pytest.fixture
def make_symlink():
    """Return a function that creates a symlink, or skips the test if not allowed."""

    def _make(link: Path, target: Path) -> Path:
        try:
            os.symlink(target, link, target_is_directory=target.is_dir())
        except OSError:
            pytest.skip(SYMLINK_SKIP_REASON)
        return link

    return _make


@pytest.fixture
def make_junction():
    """Return a function that creates a Windows junction (a folder link needing no admin)."""
    if sys.platform != "win32":
        pytest.skip("Junctions exist only on Windows")
    import _winapi

    def _make(link: Path, target: Path) -> Path:
        _winapi.CreateJunction(str(target), str(link))
        return link

    return _make


@pytest.fixture
def layout(tmp_path):
    """A workspace with one repository, plus a folder OUTSIDE the workspace.

    tmp_path/
      outside/secret.txt         <- must never be readable
      ws/                        <- the workspace
        repo/app.py
        repo/pkg/util.py
        repo/.git/config
        other-repo/notes.txt     <- inside the workspace but not inside "repo"
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET\n")

    workspace = tmp_path / "ws"
    repo = workspace / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "app.py").write_text("print('hi')\n")
    (repo / "pkg" / "util.py").write_text("def f():\n    return 1\n")
    (repo / ".git" / "config").write_text("[remote]\nurl = https://token@github.com/x/y\n")
    (workspace / "other-repo").mkdir()
    (workspace / "other-repo" / "notes.txt").write_text("notes\n")

    return {"workspace": workspace.resolve(), "repo": repo.resolve(), "outside": outside.resolve()}
