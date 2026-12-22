"""Step 2, checkout: the PR's code at its head commit, as a shallow local copy in WORKSPACE_DIR.

No LLM (D5). The code is only fetched and checked out, never run (D15), and without submodules (D17).

Cloned **without a token** (4.3, approved): D18 allows only public repos, and our read token is
public-only, so a token adds nothing to a public clone, only something that could leak.

Every git command is isolated from the machine's git setup (found in 4.3: the system config
sets a credential helper and Git LFS filters):
- GIT_CONFIG_NOSYSTEM / GIT_CONFIG_GLOBAL=<null>: no system/global config (credential helpers, LFS
  filters, aliases, autocrlf); inherited GIT_* variables (e.g. GIT_DIR) are removed.
- GIT_TERMINAL_PROMPT=0: never wait for a password (a missing or private repo fails at once).
- GIT_LFS_SKIP_SMUDGE=1, core.hooksPath=<empty folder>: no LFS downloads, no hooks.
- core.autocrlf=false: files byte for byte as on GitHub, so line numbers and evidence match.
- core.symlinks=false: a link in the repo becomes a small text file (path safety handles links anyway).
"""

import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from reviewer.state import PRInfo, PRRef, ReviewState

logger = logging.getLogger(__name__)

GIT_TIMEOUT_SECONDS = 120
GITHUB = "https://github.com"
URL_CREDENTIALS = re.compile(r"(\w+://)[^/@\s]+@")


class CheckoutError(Exception):
    """The PR's code could not be checked out."""


def checkout_dir_name(pr: PRRef, head_sha: str) -> str:
    return f"{pr.repo}-{head_sha}"


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_LFS_SKIP_SMUDGE="1",
    )
    return env


def _git_command(hooks_dir: Path, *args: str) -> list[str]:
    return [
        "git",
        "-c", f"core.hooksPath={hooks_dir}",
        "-c", "core.autocrlf=false",
        "-c", "core.symlinks=false",
        "-c", "protocol.file.allow=user",
        *args,
    ]


def _reason(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return URL_CREDENTIALS.sub(r"\1", lines[-1]) if lines else "git failed"


def _run(hooks_dir: Path, cwd: Path, *args: str) -> str:
    """Run one git command; return stdout. Raises _GitFailed with a one-line, credential-free reason."""
    try:
        done = subprocess.run(
            _git_command(hooks_dir, *args), cwd=cwd, env=_git_env(), capture_output=True, text=True,
            timeout=GIT_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        raise _GitFailed(f"git {args[0]} timed out after {GIT_TIMEOUT_SECONDS}s") from None
    except OSError as exc:
        raise _GitFailed(f"could not run git ({type(exc).__name__})") from None
    if done.returncode != 0:
        raise _GitFailed(_reason(done.stderr))
    return done.stdout


class _GitFailed(Exception):
    pass


def _remove(path: Path, workspace: Path) -> None:
    """Delete a folder inside the workspace (git marks object files read-only on Windows)."""
    if not path.resolve().is_relative_to(workspace) or path.resolve() == workspace:
        raise CheckoutError("Refusing to delete a folder outside the workspace")

    def make_writable_and_retry(func, failed_path, _exc):
        os.chmod(failed_path, stat.S_IWRITE)
        func(failed_path)

    shutil.rmtree(path, onexc=make_writable_and_retry)


def _head(hooks_dir: Path, repo: Path) -> str | None:
    try:
        return _run(hooks_dir, repo, "rev-parse", "HEAD").strip()
    except _GitFailed:
        return None


def checkout(state: ReviewState, workspace_dir: Path, remote_base: str = GITHUB) -> dict[str, Any]:
    """Return the state update {"repo_dir": "<repo>-<head sha>"} (relative to the workspace).

    Reuses an existing checkout at the same commit. Otherwise fetches into a temporary folder and
    renames it only once HEAD is verified, so a failed run never leaves a half-finished checkout.
    """
    pr: PRRef = state["pr"]
    info: PRInfo = state["pr_info"]
    sha = info.head_sha
    label = f"{pr.full_name} at {sha[:7]}"

    workspace = Path(workspace_dir).resolve()
    workspace.mkdir(parents=True, exist_ok=True)  # the analysis server needs it to exist (4.2 note)
    name = checkout_dir_name(pr, sha)
    target = workspace / name
    if target.parent != workspace:  # second layer: names come from validated PRRef / PRInfo
        raise CheckoutError(f"Bad checkout folder name for {label}")

    with tempfile.TemporaryDirectory(prefix="review-git-hooks-") as hooks:
        hooks_dir = Path(hooks)  # empty: no hooks run
        if target.is_symlink():
            raise CheckoutError(f"Checkout folder for {label} is a link")
        if target.is_dir():
            if _head(hooks_dir, target) == sha:
                logger.info("Reusing checkout of %s", label)
                return {"repo_dir": name}
            logger.info("Existing folder for %s is not at the right commit; fetching again", label)
            _remove(target, workspace)

        for old in workspace.glob(f"{name}.partial-*"):  # left over from an interrupted run
            _remove(old, workspace)
        partial = workspace / f"{name}.partial-{secrets.token_hex(4)}"
        url = f"{remote_base.rstrip('/')}/{pr.owner}/{pr.repo}.git"
        try:
            _run(hooks_dir, workspace, "init", "-q", str(partial))
            _run(hooks_dir, partial, "fetch", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules", url, sha)
            _run(hooks_dir, partial, "checkout", "-q", "--detach", "FETCH_HEAD")
            if _head(hooks_dir, partial) != sha:
                raise _GitFailed("checked-out commit does not match the PR head")
        except _GitFailed as exc:
            if partial.exists():
                _remove(partial, workspace)
            raise CheckoutError(f"Could not check out {label}: {exc}") from None
        os.replace(partial, target)

    logger.info("Checked out %s", label)
    return {"repo_dir": name}
