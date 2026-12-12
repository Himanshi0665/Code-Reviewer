"""Shared helpers for analyzers that scan a whole repository: walk its .py files and parse them.

Files are parsed with `ast`, never imported or run (D15).
"""

import ast
import os
from pathlib import Path

from analysis_server.analyzers.code_reader import MAX_FILE_BYTES

# Folders never scanned (plus any folder starting with "." and any folder holding pyvenv.cfg).
SKIP_DIR_NAMES = frozenset(
    {"__pycache__", "venv", "env", "node_modules", "build", "dist", "site-packages", "workspace"}
)


def python_files(repo: Path):
    """Yield the real path of each .py file in the repo, in a stable order.

    Never enters a linked folder: os.walk(followlinks=False) still walks into
    Windows junctions, so symlinks and junctions are removed from the walk by hand.
    Linked files are skipped, and every file is checked to be inside the repo.
    """
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not _skip_dir(here / d))
        for name in sorted(filenames):
            if not name.lower().endswith(".py"):
                continue
            path = here / name
            if path.is_symlink() or path.is_junction():
                continue
            try:
                real = path.resolve(strict=True)
            except OSError:
                continue
            if real.is_relative_to(repo) and real.is_file():
                yield real


def _skip_dir(path: Path) -> bool:
    name = path.name
    return (
        name.startswith(".")
        or name.lower() in SKIP_DIR_NAMES
        or path.is_symlink()
        or path.is_junction()
        or (path / "pyvenv.cfg").exists()
    )


def parse_file(path: Path) -> tuple[ast.Module | None, str]:
    """Return (tree, "") or (None, reason). Never raises for a bad file."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None, f"file is larger than {MAX_FILE_BYTES} bytes"
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "file is not UTF-8 text"
    except OSError:
        return None, "file could not be read"
    try:
        return ast.parse(text), ""
    except SyntaxError as error:  # also IndentationError and null bytes
        where = f" at line {error.lineno}" if error.lineno else ""
        return None, f"syntax error{where}: {error.msg}"
    except (RecursionError, MemoryError):
        return None, "file is too deeply nested to analyze"
