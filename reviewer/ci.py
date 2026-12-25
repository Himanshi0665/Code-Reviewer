"""Non-interactive mode (9.1): `prepare` saves the review instead of asking, `post` posts a saved review.

GitHub Action (9.2) uses them in two jobs: `prepare` runs the unchanged graph with no write token and saves the
review; after a person approves in a GitHub Environment, `post` posts exactly that file. Locally they work the same
way, and `post` is a dry run unless PUBLISH_DRY_RUN=false.

Files in the output folder of `prepare`:
- review.json: the PR, the reviewed head SHA and the Review (already made safe to post by reviewer.publisher).
  Written only when there is something to post; an old one is deleted first, so a stale review is never posted.
- summary.md: always written. What a person sees before approving: a header, then the review body and every
  inline comment exactly as they will be posted (what you see is what gets posted).

Text from the PR (the title) is escaped with publisher.plain(), like everything else that reaches GitHub (D14).
"""

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from reviewer.publisher import EVENT, code_span, plain
from reviewer.state import PRRef, Review, ReviewState

REVIEW_FILE = "review.json"
SUMMARY_FILE = "summary.md"
MAX_FILE_BYTES = 2 * 1024 * 1024  # a review is at most a few hundred KB; anything bigger is not ours
NO_FINDINGS = "No findings: nothing to post."
NO_PYTHON_FILES = "No Python files changed in this PR: nothing to review."


class PreparedFileError(Exception):
    """review.json is missing, too large or not valid (one clear line for the CLI)."""


class PreparedReview(BaseModel):
    """The contents of review.json: what `post` sends, nothing else."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pr: PRRef
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    review: Review


def clear_outputs(out_dir: Path) -> None:
    """Create the folder and delete old output files, so a review from an earlier run can never be posted."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in (REVIEW_FILE, SUMMARY_FILE):
        (out_dir / name).unlink(missing_ok=True)


def _write(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as file:
        file.write(text)


def write_prepared(out_dir: Path, prepared: PreparedReview) -> Path:
    path = out_dir / REVIEW_FILE
    _write(path, prepared.model_dump_json(indent=2) + "\n")
    return path


def read_prepared(path: Path) -> PreparedReview:
    """Read and check review.json. Raises PreparedFileError (never with the file's contents in the message)."""
    try:
        size = path.stat().st_size
    except OSError:
        raise PreparedFileError(f"Cannot read the review file {path.name}: it does not exist.") from None
    if size > MAX_FILE_BYTES:
        raise PreparedFileError(f"The review file {path.name} is too large ({size} bytes, limit {MAX_FILE_BYTES}).")
    try:
        return PreparedReview.model_validate_json(path.read_bytes())
    except ValidationError as exc:
        fields = sorted({".".join(str(part) for part in error["loc"]) or "(file)" for error in exc.errors()})
        raise PreparedFileError(f"The review file {path.name} is not valid: {', '.join(fields)}.") from None


def format_summary(state: ReviewState, review: Review | None, stats: str) -> str:
    """summary.md: a header, then the review exactly as it will be posted (or why there is nothing to post)."""
    pr, info = state["pr"], state["pr_info"]
    lines = [
        f"## Code review proposal: {plain(pr.full_name)} PR \\#{pr.number}",
        "",
        f"{plain(info.title)}",
        "",
        f"Head {code_span(info.head_sha)}, CI {info.ci_status}. {plain(stats)}",
        "",
    ]
    if not state["changed_files"]:
        lines.append(NO_PYTHON_FILES)
    elif review is None:
        lines.append(NO_FINDINGS)
    else:
        lines += [f"**To be posted after approval** (one {EVENT} review). Summary:", "", "---", "", review.body]
        for comment in review.comments:
            lines += ["", "---", "", f"**Inline comment on {code_span(comment.path)} line {comment.line}:**", "",
                      comment.body]
    return "\n".join(lines) + "\n"


def write_summary(out_dir: Path, text: str) -> Path:
    path = out_dir / SUMMARY_FILE
    _write(path, text)
    return path


# --- the approval gate (9.2) ----------------------------------------------------------------------------------------
# GitHub creates a missing environment with no protection rules, and then a job that uses it runs without anyone's
# approval. So the publish job first reads its environment ("Get an environment", REST API, needs actions: read) and
# stops unless a required-reviewers rule names at least one reviewer. Rule shape (seen on public repos):
# {"type": "required_reviewers", "prevent_self_review": ..., "reviewers": [{"type": "User", "reviewer": {...}}]}.

def required_reviewer_count(environment: Any) -> int:
    """How many reviewers the environment's required-reviewers rules name (0 if none or not an environment)."""
    if not isinstance(environment, dict):
        return 0
    rules = environment.get("protection_rules")
    if not isinstance(rules, list):
        return 0
    return sum(len(rule["reviewers"]) for rule in rules
               if isinstance(rule, dict) and rule.get("type") == "required_reviewers"
               and isinstance(rule.get("reviewers"), list))


def check_environment(path: Path) -> str:
    """Read GitHub's reply for the environment from `path`. Returns a one-line report, or raises PreparedFileError
    when the environment requires no reviewer (then nothing may be posted)."""
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise PreparedFileError(f"The environment file {path.name} is too large ({size} bytes).")
        environment = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise PreparedFileError(f"Cannot read the environment file {path.name}.") from None
    except ValueError:
        raise PreparedFileError(f"The environment file {path.name} is not JSON.") from None
    name = environment.get("name") if isinstance(environment, dict) else None
    shown = name if isinstance(name, str) and name else "(unnamed)"
    count = required_reviewer_count(environment)
    if count < 1:
        raise PreparedFileError(f"Environment {shown} has no required reviewers, so the review would be posted "
                                "without approval. Add a required reviewer to it (Settings, Environments): nothing "
                                "was posted.")
    bypass = environment.get("can_admins_bypass")
    return (f"Environment {shown}: {count} required reviewer(s); administrators can bypass: "
            f"{'yes' if bypass else 'no' if bypass is False else 'unknown'}.")
