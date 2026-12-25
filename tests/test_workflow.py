"""9.2: the safety rules of the reusable GitHub Action workflow (.github/workflows/review.yml).

The workflow is checked as data (parsed YAML), so a change that weakens a rule fails here before it reaches GitHub.
Fork PRs are covered by these rules only (your answer 4 in the Phase 9 plan): GitHub gives them no secrets and a
read-only token, and both jobs skip them. Dependabot PRs (9.3) get only Dependabot secrets, even when a person re-runs
them, so both jobs skip them too, by the PR's author (github.actor changes on a re-run).
"""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "review.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")
DATA = yaml.safe_load(TEXT)
JOBS = DATA["jobs"]
PREPARE, PUBLISH = JOBS["prepare"], JOBS["publish"]
SAME_REPO_ONLY = "github.event.pull_request.head.repo.full_name == github.repository"
NOT_DEPENDABOT = "github.event.pull_request.user.login != 'dependabot[bot]'"
ENVIRONMENT = "code-review"


def steps(job):
    return job["steps"]


def all_steps():
    return [step for job in JOBS.values() for step in steps(job)]


def step_named(job, start):
    (step,) = [s for s in steps(job) if s.get("name", "").startswith(start)]
    return step


def env_of(job):
    merged = {}
    for step in steps(job):
        merged.update(step.get("env", {}))
    return merged


def test_only_called_as_a_reusable_workflow():
    triggers = DATA[True]  # PyYAML reads the key `on` as True (YAML 1.1)
    assert list(triggers) == ["workflow_call"]
    assert triggers["workflow_call"]["secrets"] == {
        "GROQ_API_KEY": {"description": "Groq API key for the LLM", "required": True}}


def test_never_pull_request_target():
    code = [line.split("#")[0] for line in TEXT.splitlines()]  # the header comment may warn against it
    assert not any("pull_request_target" in line for line in code)


def test_both_jobs_skip_fork_and_dependabot_prs():
    assert PREPARE["if"] == f"github.event_name == 'pull_request' && {SAME_REPO_ONLY} && {NOT_DEPENDABOT}"
    assert PUBLISH["if"] == f"needs.prepare.outputs.has_review == 'true' && {SAME_REPO_ONLY} && {NOT_DEPENDABOT}"


@pytest.mark.parametrize("job", ["prepare", "publish"])
def test_dependabot_is_skipped_by_the_pr_author_not_the_actor(job):
    condition = JOBS[job]["if"]
    assert NOT_DEPENDABOT in condition
    assert "github.actor" not in condition  # a person re-running a Dependabot run would not be skipped


@pytest.mark.parametrize("step", [s for s in all_steps() if "uses" in s], ids=lambda s: s["uses"].split("@")[0])
def test_every_action_is_pinned_by_commit_sha(step):
    assert re.fullmatch(r"[a-z0-9-]+/[a-z0-9-]+@[0-9a-f]{40}", step["uses"])
    line = next(line for line in TEXT.splitlines() if step["uses"] in line)
    assert re.search(r"# v\d+\.\d+\.\d+$", line)  # the version the SHA stands for


def test_token_permissions_are_minimal():
    assert DATA["permissions"] == {}
    assert PREPARE["permissions"] == {"contents": "read", "pull-requests": "read", "checks": "read"}
    assert PUBLISH["permissions"] == {"actions": "read", "pull-requests": "write"}


def test_publish_waits_for_approval_and_runs_only_with_a_review():
    assert PUBLISH["environment"] == ENVIRONMENT
    assert PUBLISH["needs"] == "prepare"
    assert PUBLISH["if"].startswith("needs.prepare.outputs.has_review == 'true' && ")
    assert PREPARE["outputs"] == {"has_review": "${{ steps.review.outputs.has_review }}"}


def test_publish_checks_the_environment_before_posting():
    names = [s.get("name", s.get("uses", "")) for s in steps(PUBLISH)]
    check = next(i for i, n in enumerate(names) if n.startswith("Check that the code-review environment"))
    post = next(i for i, n in enumerate(names) if n.startswith("Post exactly the approved review"))
    assert check < post
    run = steps(PUBLISH)[check]["run"]
    assert f"/environments/{ENVIRONMENT}\"" in run  # the same environment the job waits on
    assert "curl -fsS" in run  # -f: an HTTP error (403, 404) fails the step, so nothing is posted
    assert "python -m reviewer check-environment" in run


def test_dry_run_is_off_only_in_publish():
    assert env_of(PREPARE)["PUBLISH_DRY_RUN"] == "true"
    assert env_of(PUBLISH)["PUBLISH_DRY_RUN"] == "false"
    assert "GITHUB_WRITE_TOKEN" not in env_of(PREPARE)
    assert env_of(PUBLISH)["GITHUB_WRITE_TOKEN"] == "${{ github.token }}"


def test_llm_only_in_prepare_and_without_cache():
    assert env_of(PREPARE)["LLM_CACHE"] == "false"
    assert env_of(PREPARE)["GROQ_API_KEY"] == "${{ secrets.GROQ_API_KEY }}"
    assert "GROQ_API_KEY" not in env_of(PUBLISH)
    assert TEXT.count("secrets.GROQ_API_KEY") == 1


def test_reviews_and_posts_only_to_the_repo_it_runs_in():
    for job in (PREPARE, PUBLISH):
        assert env_of(job)["ALLOWED_REPOS"] == "${{ github.repository }}"


@pytest.mark.parametrize("step", [s for s in all_steps() if "run" in s], ids=lambda s: s.get("name", "run")[:40])
def test_no_expressions_inside_scripts(step):
    """Values reach scripts only through env:, so text from a PR can never become a command."""
    assert "${{" not in step["run"]


def test_the_reviewer_runs_its_own_code_and_never_checks_out_the_pr():
    assert "actions/checkout" not in TEXT
    for job in (PREPARE, PUBLISH):
        first = steps(job)[0]
        assert first["env"] == {"REVIEWER_REPO": "${{ job.workflow_repository }}",
                                "REVIEWER_SHA": "${{ job.workflow_sha }}"}
        assert '"https://github.com/$REVIEWER_REPO" "$REVIEWER_SHA"' in first["run"]
        assert "--no-recurse-submodules" in first["run"]


def test_dependencies_are_locked_without_dev_tools():
    for job in (PREPARE, PUBLISH):
        assert step_named(job, "Install the reviewer")["run"] == "uv sync --locked --no-dev"


def test_github_mcp_server_is_pinned_and_checked():
    docs = (ROOT / "docs" / "github_server.md").read_text(encoding="utf-8")
    (docs_version,) = re.findall(r"releases/tag/v([\d.]+)\)", docs)
    assert DATA["env"]["GITHUB_MCP_SERVER_VERSION"] == docs_version
    assert re.fullmatch(r"[0-9a-f]{64}", DATA["env"]["GITHUB_MCP_SERVER_SHA256"])
    run = step_named(PREPARE, "Download GitHub's MCP server")["run"]
    assert "sha256sum -c -" in run and run.index("sha256sum") < run.index("tar -xzf")


def test_artifact_is_kept_7_days():
    upload = next(s for s in steps(PREPARE) if s.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["with"]["retention-days"] == 7
    assert upload["with"]["if-no-files-found"] == "error"


def test_one_run_per_pr():
    assert DATA["concurrency"] == {
        "group": "code-reviewer-${{ github.repository }}-pr-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True}
