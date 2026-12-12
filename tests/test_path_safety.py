import pytest

from analysis_server.errors import AnalysisError, PathSafetyError
from analysis_server.path_safety import (
    get_workspace_dir,
    resolve_file,
    resolve_repo_dir,
)

# --- get_workspace_dir -------------------------------------------------------


def test_workspace_from_env(monkeypatch, layout):
    monkeypatch.setenv("WORKSPACE_DIR", str(layout["workspace"]))
    assert get_workspace_dir() == layout["workspace"]


def test_workspace_default_is_relative_to_cwd(monkeypatch, tmp_path):
    monkeypatch.delenv("WORKSPACE_DIR", raising=False)
    (tmp_path / "workspace").mkdir()
    monkeypatch.chdir(tmp_path)
    assert get_workspace_dir() == (tmp_path / "workspace").resolve()


def test_workspace_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "nope"))
    with pytest.raises(AnalysisError, match="does not exist"):
        get_workspace_dir()


def test_workspace_is_a_file(monkeypatch, tmp_path):
    (tmp_path / "f.txt").write_text("x")
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "f.txt"))
    with pytest.raises(AnalysisError, match="not a folder"):
        get_workspace_dir()


# --- resolve_repo_dir --------------------------------------------------------


def test_repo_dir_ok(layout):
    assert resolve_repo_dir(layout["workspace"], "repo") == layout["repo"]


@pytest.mark.parametrize("bad", ["..", "../outside", "repo/../../outside", "repo/../.."])
def test_repo_dir_dotdot_attack(layout, bad):
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_repo_dir(layout["workspace"], bad)


def test_repo_dir_absolute_outside(layout):
    with pytest.raises(PathSafetyError, match="relative path"):
        resolve_repo_dir(layout["workspace"], str(layout["outside"]))


@pytest.mark.parametrize("bad", ["/etc", "C:foo", "C:\\Windows", "\\\\server\\share", "//server/share"])
def test_repo_dir_absolute_drive_and_network_forms(layout, bad):
    with pytest.raises(PathSafetyError, match="relative path"):
        resolve_repo_dir(layout["workspace"], bad)


@pytest.mark.parametrize("bad", ["", "   "])
def test_repo_dir_empty(layout, bad):
    with pytest.raises(PathSafetyError, match="empty"):
        resolve_repo_dir(layout["workspace"], bad)


@pytest.mark.parametrize("same", [".", "repo/.."])
def test_repo_dir_cannot_be_workspace_itself(layout, same):
    with pytest.raises(PathSafetyError, match="not the workspace itself"):
        resolve_repo_dir(layout["workspace"], same)


def test_repo_dir_missing(layout):
    with pytest.raises(AnalysisError, match="not found"):
        resolve_repo_dir(layout["workspace"], "no-such-repo")


def test_repo_dir_is_a_file(layout):
    (layout["workspace"] / "file.txt").write_text("x")
    with pytest.raises(AnalysisError, match="not a folder"):
        resolve_repo_dir(layout["workspace"], "file.txt")


# --- resolve_file ------------------------------------------------------------


@pytest.mark.parametrize("name", ["app.py", "pkg/util.py", "pkg\\util.py", "pkg/../app.py"])
def test_file_ok(layout, name):
    assert resolve_file(layout["repo"], name).is_file()


@pytest.mark.parametrize("bad", ["../../outside/secret.txt", "../other-repo/notes.txt"])
def test_file_dotdot_attack(layout, bad):
    # Escaping to another repo in the same workspace is also rejected.
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_file(layout["repo"], bad)


def test_file_absolute_outside(layout):
    with pytest.raises(PathSafetyError, match="relative path"):
        resolve_file(layout["repo"], str(layout["outside"] / "secret.txt"))


@pytest.mark.parametrize("blocked", [".git/config", ".GIT/config", "pkg/../.git/config"])
def test_file_in_git_folder_blocked(layout, blocked):
    with pytest.raises(PathSafetyError, match=r"\.git"):
        resolve_file(layout["repo"], blocked)


def test_file_missing(layout):
    with pytest.raises(AnalysisError, match="not found"):
        resolve_file(layout["repo"], "missing.py")


def test_file_is_a_folder(layout):
    with pytest.raises(AnalysisError, match="Not a regular file"):
        resolve_file(layout["repo"], "pkg")


def test_error_never_reveals_real_outside_path(layout):
    with pytest.raises(PathSafetyError) as exc_info:
        resolve_file(layout["repo"], "../../outside/secret.txt")
    assert str(layout["outside"]) not in str(exc_info.value)


# --- symlinks (D16) ----------------------------------------------------------


def test_symlink_file_pointing_outside(layout, make_symlink):
    make_symlink(layout["repo"] / "link.txt", layout["outside"] / "secret.txt")
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_file(layout["repo"], "link.txt")


def test_symlink_folder_pointing_outside(layout, make_symlink):
    make_symlink(layout["repo"] / "linkdir", layout["outside"])
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_file(layout["repo"], "linkdir/secret.txt")


def test_symlink_repo_dir_pointing_outside(layout, make_symlink):
    make_symlink(layout["workspace"] / "evil-repo", layout["outside"])
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_repo_dir(layout["workspace"], "evil-repo")


def test_symlink_to_git_folder_blocked(layout, make_symlink):
    make_symlink(layout["repo"] / "innocent.txt", layout["repo"] / ".git" / "config")
    with pytest.raises(PathSafetyError, match=r"\.git"):
        resolve_file(layout["repo"], "innocent.txt")


def test_symlink_pointing_inside_is_allowed(layout, make_symlink):
    make_symlink(layout["repo"] / "alias.py", layout["repo"] / "app.py")
    assert resolve_file(layout["repo"], "alias.py") == layout["repo"] / "app.py"


def test_broken_symlink_is_not_found(layout, make_symlink):
    make_symlink(layout["repo"] / "broken.txt", layout["repo"] / "does-not-exist.txt")
    with pytest.raises(AnalysisError, match="not found"):
        resolve_file(layout["repo"], "broken.txt")


def test_symlink_error_never_reveals_target(layout, make_symlink):
    make_symlink(layout["repo"] / "link.txt", layout["outside"] / "secret.txt")
    with pytest.raises(PathSafetyError) as exc_info:
        resolve_file(layout["repo"], "link.txt")
    assert str(layout["outside"]) not in str(exc_info.value)


# --- Windows junctions -------------------------------------------------------


def test_junction_folder_pointing_outside(layout, make_junction):
    make_junction(layout["repo"] / "junc", layout["outside"])
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_file(layout["repo"], "junc/secret.txt")


def test_junction_repo_dir_pointing_outside(layout, make_junction):
    make_junction(layout["workspace"] / "evil-repo", layout["outside"])
    with pytest.raises(PathSafetyError, match="outside"):
        resolve_repo_dir(layout["workspace"], "evil-repo")
