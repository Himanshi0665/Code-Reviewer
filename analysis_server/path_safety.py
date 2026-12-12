"""Path safety: every path the analyzers touch must stay inside WORKSPACE_DIR.

Rules (Security Model #5, D16):
- Real paths are checked: symlinks and Windows junctions are resolved first,
  so a link inside the workspace that points outside it is rejected.
- A repo_dir must be a folder inside the workspace (not the workspace itself).
- A file must be a relative path whose real path is inside its repository.
- Anything under a `.git` folder is blocked (it can hold credentials, e.g. in .git/config).

Known limitation: the path is checked and then opened, so in theory a link
could be swapped in between ("check-then-open" race). That needs someone who
can already write inside our workspace. Callers open the returned real path,
not the original string, which keeps the gap small.
"""

import os
from pathlib import Path, PureWindowsPath

from analysis_server.errors import AnalysisError, PathSafetyError

DEFAULT_WORKSPACE_DIR = "./workspace"


def get_workspace_dir() -> Path:
    """Return the real path of WORKSPACE_DIR, read from the environment only.

    The analysis server never reads `.env`: that file holds tokens it does not need.
    The MCP client passes WORKSPACE_DIR (ideally an absolute path) when it starts the server.
    """
    raw = os.environ.get("WORKSPACE_DIR") or DEFAULT_WORKSPACE_DIR
    try:
        workspace = Path(raw).resolve(strict=True)
    except OSError:
        raise AnalysisError(f"WORKSPACE_DIR does not exist: {raw}") from None
    if not workspace.is_dir():
        raise AnalysisError(f"WORKSPACE_DIR is not a folder: {raw}")
    return workspace


def _check_relative(path: str, what: str) -> None:
    """Reject empty, absolute, drive (`C:foo`) and network (`\\\\server\\share`) paths."""
    if not path or not path.strip():
        raise PathSafetyError(f"{what} must not be empty")
    # PureWindowsPath catches Windows forms on every OS; Path catches POSIX "/x".
    win = PureWindowsPath(path)
    if win.drive or win.root or Path(path).is_absolute():
        raise PathSafetyError(f"{what} must be a relative path: '{path}'")


def _resolve_inside(base: Path, path: str, what: str) -> Path:
    """Resolve base/path to its real path and check it is inside base."""
    _check_relative(path, what)
    try:
        real = (base / path).resolve(strict=True)
    except OSError:
        # Missing, or a broken link. Same message either way: do not reveal more.
        raise AnalysisError(f"{what} not found: '{path}'") from None
    if not real.is_relative_to(base):
        raise PathSafetyError(f"{what} is outside the allowed folder: '{path}'")
    # Case-insensitive: on Windows ".GIT" is the same folder as ".git".
    if any(part.lower() == ".git" for part in real.relative_to(base).parts):
        raise PathSafetyError(f"{what} is inside a .git folder, which is blocked: '{path}'")
    return real


def resolve_repo_dir(workspace: Path, repo_dir: str) -> Path:
    """Return the real path of a repository folder inside the workspace.

    `workspace` must already be a real path (from get_workspace_dir()).
    `repo_dir` is relative to the workspace, e.g. "demo-repo-1a2b3c".
    """
    repo = _resolve_inside(workspace, repo_dir, "Repository folder")
    if repo == workspace:
        raise PathSafetyError(f"Repository folder must be inside the workspace, not the workspace itself: '{repo_dir}'")
    if not repo.is_dir():
        raise AnalysisError(f"Repository folder is not a folder: '{repo_dir}'")
    return repo


def resolve_file(repo: Path, file: str) -> Path:
    """Return the real path of a regular file inside the repository.

    `repo` must already be a real path (from resolve_repo_dir()).
    `file` is relative to the repository, e.g. "src/app.py".
    """
    real = _resolve_inside(repo, file, "File")
    if not real.is_file():
        raise AnalysisError(f"Not a regular file: '{file}'")
    return real


def resolve_py_files(repo: Path, files: list[str]) -> list[str]:
    """Check a list of files for a scanner; return safe repo-relative paths, no duplicates.

    Every file must be a .py file (D13) that passes resolve_file(). The returned paths
    use forward slashes and are relative to the repository's real path.
    """
    if not files:
        raise AnalysisError("files must contain at least one file")
    targets: list[str] = []
    for file in files:
        if not file.lower().endswith(".py"):
            raise AnalysisError(f"Only Python (.py) files can be scanned: '{file}'")
        relative = resolve_file(repo, file).relative_to(repo).as_posix()
        if relative not in targets:
            targets.append(relative)
    return targets
