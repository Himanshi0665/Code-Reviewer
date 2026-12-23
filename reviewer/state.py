"""What the reviewer graph remembers (ReviewState) and the shared Finding model (Section 4.4).

ReviewState is a TypedDict, LangGraph's recommended state type (4.1). The data inside it are
Pydantic models, so values are validated where they are created (in the node that builds them).
A Pydantic state would only validate the graph's input, not what each node writes.

An update replaces the value (no reducers). Each key is written by one node, except final_findings: validate
writes it, and human_approval may replace it with an edited copy (6.2). They run one after the other, so plain
replacement is right.
"""

from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator

Category = Literal["bug", "security", "error_handling", "missing_test"]
Severity = Literal["high", "medium", "low"]
Source = Literal["bandit", "ruff", "llm"]
CIStatus = Literal["success", "failure", "pending", "none"]  # from the PR's check runs (3.3)
Approval = Literal["approved", "rejected"]

# GitHub's rules: owner = letters, digits and single hyphens (no leading hyphen), at most 39;
# repository = letters, digits, '.', '_', '-', at most 100.
OWNER_PATTERN = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$"
REPO_PATTERN = r"^[A-Za-z0-9._-]{1,100}$"


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PRRef(_Model):
    """Which pull request to review."""

    owner: str = Field(pattern=OWNER_PATTERN)
    repo: str = Field(pattern=REPO_PATTERN)
    number: int = Field(ge=1)

    @field_validator("repo")
    @classmethod
    def not_dots(cls, repo: str) -> str:
        if repo in {".", ".."}:
            raise ValueError("repo cannot be '.' or '..'")
        return repo

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


class PRInfo(_Model):
    """Facts about the PR from GitHub (fetch_pr). The PR description is left out on purpose (D14)."""

    title: str
    author: str
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    base_ref: str = Field(min_length=1)
    url: str = Field(pattern=r"^https://")
    ci_status: CIStatus


class Finding(_Model):
    """One review finding (Section 4.4), the same shape for bandit, ruff and the LLM."""

    file: str = Field(min_length=1, description="Path relative to the repository root, with '/' separators")
    line: int = Field(ge=1, description="Line number in the PR's new version of the file")
    category: Category
    severity: Severity
    message: str = Field(min_length=1)
    evidence: str = Field(min_length=1, description="The code snippet the finding is about")
    source: Source
    # Added in 4.4 (approved, an addition to Section 4.4's format): the scanner's rule, e.g. B608 or E722.
    # None for LLM findings. Helps 5.4's de-duplication and the 7.5 analysis.
    rule_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,50}$")

    @field_validator("file")
    @classmethod
    def relative_path(cls, file: str) -> str:
        if file.startswith("/") or "\\" in file or (len(file) > 1 and file[1] == ":"):
            raise ValueError("file must be a relative path with '/' separators")
        if ".." in file.split("/"):
            raise ValueError("file must not contain '..'")
        return file

    @field_validator("message", "evidence")
    @classmethod
    def not_blank(cls, text: str) -> str:
        if not text.strip():
            raise ValueError("must not be blank")
        return text


class DroppedFinding(_Model):
    """A finding that validate removed, and why (5.4 code checks, 5.5 "LLM check: ..."). Kept in the state for the
    7.5 error analysis (5.6)."""

    finding: Finding
    reason: str = Field(min_length=1)


class ReviewComment(_Model):
    """One inline comment of a review (6.3): on a changed line of the PR's new version (side RIGHT)."""

    path: str = Field(min_length=1)
    line: int = Field(ge=1)
    body: str = Field(min_length=1)


class Review(_Model):
    """The review as it would be posted (6.3): the summary body plus inline comments, already made safe for GitHub.

    6.4 posts it as one PR review with event COMMENT. Built only from final_findings (what you see is what gets
    posted)."""

    body: str = Field(min_length=1)
    comments: list[ReviewComment]


class PostedReview(_Model):
    """A review GitHub accepted (6.4): its id and its link."""

    id: int
    url: str = Field(pattern=r"^https://github\.com/")


# Model types that may be restored from a checkpoint, as (module, class name) pairs.
# 6.1 MUST pass this to the checkpointer: JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES).
# Without it, langgraph 1.3.2 logs "Deserializing unregistered type ... will be blocked in a future
# version", and in strict mode (LANGGRAPH_STRICT_MSGPACK=true) a model silently comes back as a dict.
# Every model defined in this module must be listed (a test checks this).
CHECKPOINT_TYPES: list[tuple[str, str]] = [
    (__name__, PRRef.__name__),
    (__name__, PRInfo.__name__),
    (__name__, Finding.__name__),
    (__name__, DroppedFinding.__name__),
    (__name__, ReviewComment.__name__),
    (__name__, Review.__name__),
    (__name__, PostedReview.__name__),
]


class ReviewState(TypedDict, total=False):
    """The graph's state. `total=False`: nodes fill keys in as the run goes."""

    pr: PRRef  # input (CLI)
    pr_info: PRInfo  # fetch_pr
    changed_files: list[str]  # fetch_pr: .py files only
    changed_lines: dict[str, list[int]]  # fetch_pr: file -> changed line numbers (new-file side)
    repo_dir: str  # checkout: folder relative to WORKSPACE_DIR (what the MCP tools take)
    static_findings: list[Finding]  # static_scan
    candidate_findings: list[Finding]  # investigate
    final_findings: list[Finding]  # validate: static + LLM findings that passed both checks; edited at approval
    dropped_findings: list[DroppedFinding]  # validate: every dropped LLM finding with its reason (for 7.5)
    approval: Approval | None  # human_approval
    review: Review  # publish: the formatted review (6.3); in a dry run it is only printed
    posted: PostedReview  # publish: the review GitHub accepted (6.4; not in a dry run)
