"""4.3: checkout node, against local git repos used as remotes (file://), no network."""

import logging
import os
import subprocess

import pytest

from reviewer.nodes import checkout as node
from reviewer.nodes.checkout import CheckoutError, _reason, checkout
from reviewer.state import PRInfo, PRRef

ISOLATED = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}


def git(cwd, *args):
    """Git for building test repos: isolated config, fixed identity, local submodules allowed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | ISOLATED
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always",
           "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main", *args]
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


def make_remote(base, files, owner="owner", repo="repo", setup=None):
    """Create base/owner/repo.git (bare) with one commit holding `files`. Returns the commit sha."""
    work = base / f"work-{repo}"
    work.mkdir(parents=True)
    git(work, "init", "-q")
    for name, content in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
    git(work, "add", "-A")
    if setup:
        setup(work)
    git(work, "commit", "-q", "-m", "c1")
    sha = git(work, "rev-parse", "HEAD")
    (base / owner).mkdir(parents=True, exist_ok=True)
    git(base, "clone", "-q", "--bare", str(work), str(base / owner / f"{repo}.git"))
    return sha


def state_for(sha, owner="owner", repo="repo"):
    return {
        "pr": PRRef(owner=owner, repo=repo, number=1),
        "pr_info": PRInfo(title="t", author="u", head_sha=sha, base_ref="main",
                          url="https://github.com/owner/repo/pull/1", ci_status="none"),
    }


@pytest.fixture
def remote(tmp_path):
    base = tmp_path / "remotes"
    sha = make_remote(base, {"shop/app.py": "def f():\n    return 1\n", "README.md": "hi\n"})
    return base.as_uri(), sha


@pytest.fixture
def git_calls(monkeypatch):
    """Record every git command the node runs (still runs them)."""
    calls = []
    real_run = subprocess.run

    def recording_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(node.subprocess, "run", recording_run)
    return calls


def git_subcommand(cmd):
    i = 1
    while cmd[i] == "-c":
        i += 2
    return cmd[i]


# --- fresh checkout and reuse ------------------------------------------------------------------------------


def test_fresh_checkout_at_the_exact_commit(tmp_path, remote):
    base, sha = remote
    workspace = tmp_path / "does" / "not" / "exist" / "yet"

    update = checkout(state_for(sha), workspace, remote_base=base)

    assert update == {"repo_dir": f"repo-{sha}"}
    repo = workspace / f"repo-{sha}"
    assert git(repo, "rev-parse", "HEAD") == sha
    assert git(repo, "rev-list", "--count", "HEAD") == "1"  # shallow: one commit
    assert (repo / ".git" / "shallow").exists()
    assert (repo / "shop" / "app.py").read_bytes() == b"def f():\n    return 1\n"  # byte for byte, no CRLF
    assert [p.name for p in workspace.iterdir()] == [f"repo-{sha}"]  # no .partial-* left


def test_second_call_reuses_without_fetching(tmp_path, remote, git_calls):
    base, sha = remote
    checkout(state_for(sha), tmp_path / "ws", remote_base=base)
    git_calls.clear()

    assert checkout(state_for(sha), tmp_path / "ws", remote_base=base) == {"repo_dir": f"repo-{sha}"}

    assert [git_subcommand(cmd) for cmd, _ in git_calls] == ["rev-parse"]  # only the HEAD check


def test_folder_at_another_commit_is_fetched_again(tmp_path, remote):
    base, sha = remote
    stale = tmp_path / "ws" / f"repo-{sha}"
    stale.mkdir(parents=True)
    git(stale, "init", "-q")
    (stale / "other.py").write_text("x = 1\n")
    git(stale, "add", "-A")
    git(stale, "commit", "-q", "-m", "other")

    checkout(state_for(sha), tmp_path / "ws", remote_base=base)

    assert git(stale, "rev-parse", "HEAD") == sha
    assert not (stale / "other.py").exists()


def test_folder_that_is_not_a_git_repo_is_replaced(tmp_path, remote):
    base, sha = remote
    junk = tmp_path / "ws" / f"repo-{sha}"
    junk.mkdir(parents=True)
    (junk / "junk.txt").write_text("half-finished")

    checkout(state_for(sha), tmp_path / "ws", remote_base=base)

    assert git(junk, "rev-parse", "HEAD") == sha and not (junk / "junk.txt").exists()


def test_leftover_partial_folder_is_removed(tmp_path, remote):
    base, sha = remote
    leftover = tmp_path / "ws" / f"repo-{sha}.partial-deadbeef"
    (leftover / ".git" / "objects").mkdir(parents=True)
    readonly = leftover / ".git" / "objects" / "pack.idx"
    readonly.write_text("x")
    readonly.chmod(0o444)  # git's object files are read-only; removal must still work

    checkout(state_for(sha), tmp_path / "ws", remote_base=base)

    assert not leftover.exists()


# --- failures --------------------------------------------------------------------------------------------------


def test_unknown_commit_is_a_clean_error_and_leaves_nothing(tmp_path, remote):
    base, _ = remote
    missing = "0" * 40

    with pytest.raises(CheckoutError, match=r"^Could not check out owner/repo at 0000000: ") as info:
        checkout(state_for(missing), tmp_path / "ws", remote_base=base)

    assert "\n" not in str(info.value)  # one line
    assert list((tmp_path / "ws").iterdir()) == []  # no final folder, no partial folder


def test_missing_repo_fails_without_prompting(tmp_path, remote):
    base, sha = remote

    with pytest.raises(CheckoutError, match="Could not check out owner/nope"):
        checkout(state_for(sha, repo="nope"), tmp_path / "ws", remote_base=base)


def test_timeout_is_a_clean_error(tmp_path, remote, monkeypatch):
    base, sha = remote
    real_run = subprocess.run

    def slow_fetch(cmd, **kwargs):
        if git_subcommand(cmd) == "fetch":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(node.subprocess, "run", slow_fetch)

    with pytest.raises(CheckoutError, match=r"git fetch timed out after 120s$"):
        checkout(state_for(sha), tmp_path / "ws", remote_base=base)
    assert list((tmp_path / "ws").iterdir()) == []


def test_git_not_installed(tmp_path, remote, monkeypatch):
    base, sha = remote

    def no_git(cmd, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(node.subprocess, "run", no_git)

    with pytest.raises(CheckoutError, match=r"could not run git \(FileNotFoundError\)"):
        checkout(state_for(sha), tmp_path / "ws", remote_base=base)


@pytest.mark.parametrize("stderr, reason", [
    ("fatal: unable to access 'https://user:s3cret@github.com/o/r.git/': Could not resolve host\n",
     "fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host"),
    ("warning: x\nfatal: remote error: upload-pack: not our ref 00\n", "fatal: remote error: upload-pack: not our ref 00"),
    ("", "git failed"),
])
def test_reason_is_last_line_without_credentials(stderr, reason):
    assert _reason(stderr) == reason


# --- safety: submodules, links, isolation ---------------------------------------------------------------------------


def test_submodules_are_not_cloned(tmp_path):
    base = tmp_path / "remotes"
    make_remote(base, {"lib.py": "SECRET = 'from the submodule'\n"}, repo="sublib")
    sub_url = (base / "owner" / "sublib.git").as_uri()
    sha = make_remote(base, {"app.py": "x = 1\n"}, setup=lambda work: git(work, "submodule", "add", "-q", sub_url, "vendor/sublib"))

    checkout(state_for(sha), tmp_path / "ws", remote_base=base.as_uri())

    repo = tmp_path / "ws" / f"repo-{sha}"
    assert (repo / ".gitmodules").exists()  # the PR does have a submodule...
    sub = repo / "vendor" / "sublib"
    assert not sub.exists() or list(sub.iterdir()) == []  # ...but its folder is empty
    assert not (repo / ".git" / "modules").exists()  # and nothing was fetched for it
    assert "from the submodule" not in "".join(p.read_text(errors="ignore") for p in repo.rglob("*.py"))


def test_symlink_in_repo_becomes_a_plain_file(tmp_path):
    base = tmp_path / "remotes"

    def add_symlink(work):
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=work, input="../../outside/secret",
                              capture_output=True, text=True, check=True, env=os.environ | ISOLATED).stdout.strip()
        git(work, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.py")

    sha = make_remote(base, {"app.py": "x = 1\n"}, setup=add_symlink)

    checkout(state_for(sha), tmp_path / "ws", remote_base=base.as_uri())

    link = tmp_path / "ws" / f"repo-{sha}" / "link.py"
    assert not link.is_symlink()
    assert link.read_text() == "../../outside/secret"  # just text: core.symlinks=false


def test_git_runs_isolated(tmp_path, remote, git_calls, monkeypatch):
    base, sha = remote
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))  # would redirect git if inherited

    checkout(state_for(sha), tmp_path / "ws", remote_base=base)

    for cmd, kwargs in git_calls:
        env = kwargs["env"]
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_LFS_SKIP_SMUDGE"] == "1"
        assert "GIT_DIR" not in env
        flags = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-c"]
        assert "core.autocrlf=false" in flags and "core.symlinks=false" in flags
        assert any(f.startswith("core.hooksPath=") for f in flags)
        assert kwargs["timeout"] == 120
    fetch = next(cmd for cmd, _ in git_calls if git_subcommand(cmd) == "fetch")
    assert {"--depth", "1", "--no-tags", "--no-recurse-submodules"} <= set(fetch)
    assert not any("submodule" == git_subcommand(cmd) for cmd, _ in git_calls)


def test_logs_name_only_the_repo_and_short_sha(tmp_path, remote, caplog):
    base, sha = remote
    caplog.set_level(logging.DEBUG, logger="reviewer.nodes.checkout")

    checkout(state_for(sha), tmp_path / "ws", remote_base=base)

    assert caplog.messages == [f"Checked out owner/repo at {sha[:7]}"]
