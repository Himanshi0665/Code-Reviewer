"""9.1: the files of the non-interactive mode (reviewer.ci): review.json and summary.md."""

import json
import re

import pytest

from reviewer import cli
from reviewer.ci import (
    MAX_FILE_BYTES,
    NO_FINDINGS,
    NO_PYTHON_FILES,
    REVIEW_FILE,
    SUMMARY_FILE,
    PreparedFileError,
    PreparedReview,
    check_environment,
    clear_outputs,
    format_summary,
    read_prepared,
    required_reviewer_count,
    write_prepared,
)
from reviewer.publisher import build_review, plain
from reviewer.state import Finding, PRInfo, PRRef

PR1 = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)
SHA = "f9a83a2c88ab287eb1cb8a0e48f07b75d182da23"
INLINE = Finding(file="shop/catalog.py", line=55, category="security", severity="medium",
                 message="Possible SQL injection @someone [x](https://example.com).",
                 evidence="f\"SELECT ... WHERE name = '{name}'\"", source="bandit", rule_id="B608")
ELSEWHERE = Finding(file="shop/pricing.py", line=24, category="missing_test", severity="low",
                    message="round_to_nickel has no tests.", evidence="def round_to_nickel(cents):", source="llm")
STATS = "LLM groq openai/gpt-oss-120b: 0 call(s) (+2 from cache), 0 tokens. Total time 5.0 s."


def state(findings=(INLINE, ELSEWHERE), title="Add exact name lookup", files=("shop/catalog.py",)):
    return {
        "pr": PR1,
        "pr_info": PRInfo(title=title, author="Himanshi0665", head_sha=SHA, base_ref="main",
                          url="https://github.com/Himanshi0665/demo-repo/pull/1", ci_status="pending"),
        "changed_files": list(files), "changed_lines": {"shop/catalog.py": [55]},
        "final_findings": list(findings),
    }


def prepared():
    return PreparedReview(pr=PR1, head_sha=SHA, review=build_review(state()))


# --- review.json ----------------------------------------------------------------------------------------------------

def test_round_trip(tmp_path):
    path = write_prepared(tmp_path, prepared())
    assert path == tmp_path / REVIEW_FILE
    assert read_prepared(path) == prepared()
    assert path.read_bytes().count(b"\r") == 0  # LF on every OS, so the file is the same everywhere


def good_json():
    return json.loads(prepared().model_dump_json())


@pytest.mark.parametrize("change, field", [
    (lambda d: d.update(extra=1), "extra"),
    (lambda d: d.update(head_sha="abc"), "head_sha"),
    (lambda d: d["pr"].update(owner="-bad"), "pr.owner"),
    (lambda d: d["review"].update(body=""), "review.body"),
    (lambda d: d["review"]["comments"].append({"path": "a.py", "line": 0, "body": "x"}), "review.comments.1.line"),
    (lambda d: d.pop("review"), "review"),
])
def test_invalid_files_are_refused_naming_the_field(tmp_path, change, field):
    data = good_json()
    change(data)
    path = tmp_path / REVIEW_FILE
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(PreparedFileError) as info:
        read_prepared(path)
    assert field in str(info.value)


def test_not_json_is_refused_without_showing_the_contents(tmp_path):
    path = tmp_path / REVIEW_FILE
    path.write_text("SECRET-LOOKING-CONTENT {", encoding="utf-8")
    with pytest.raises(PreparedFileError) as info:
        read_prepared(path)
    assert "SECRET-LOOKING-CONTENT" not in str(info.value)


def test_missing_file(tmp_path):
    with pytest.raises(PreparedFileError, match="does not exist"):
        read_prepared(tmp_path / REVIEW_FILE)


def test_too_large_file_is_refused_before_reading(tmp_path):
    path = tmp_path / REVIEW_FILE
    path.write_bytes(b" " * (MAX_FILE_BYTES + 1))
    with pytest.raises(PreparedFileError, match="too large"):
        read_prepared(path)


def test_clear_outputs_deletes_only_the_old_outputs(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    for name in (REVIEW_FILE, SUMMARY_FILE, "other.txt"):
        (out / name).write_text("old", encoding="utf-8")
    clear_outputs(out)
    assert sorted(p.name for p in out.iterdir()) == ["other.txt"]
    clear_outputs(tmp_path / "new" / "folder")  # created if missing
    assert (tmp_path / "new" / "folder").is_dir()


# --- summary.md -----------------------------------------------------------------------------------------------------

def test_summary_shows_exactly_what_will_be_posted():
    review = build_review(state())
    summary = format_summary(state(), review, STATS)
    assert review.body in summary
    assert review.comments  # the B608 finding is inline
    for comment in review.comments:
        assert comment.body in summary
        assert f"line {comment.line}:" in summary
    assert summary.index(review.body) < summary.index(review.comments[0].body)


def test_summary_escapes_the_pr_title():
    title = "@someone [x](https://example.com) <img src=x> \x1b[2J ![i](https://example.com/i.png)"
    summary = format_summary(state(title=title), build_review(state()), STATS)
    title_line = summary.splitlines()[2]
    assert title_line == plain(title)  # escaped like every text the publisher posts
    assert "@\u200bsomeone" in title_line  # a zero-width space after @: no mention
    assert "\x1b" not in title_line and "\\x1b" in title_line  # the control character shown as an escape
    assert not re.search(r"(?<!\\)[<>\[\]()!]", title_line)  # no unescaped markdown or HTML punctuation


def test_summary_without_findings():
    summary = format_summary(state(findings=()), None, STATS)
    assert NO_FINDINGS in summary and "To be posted" not in summary


def test_summary_without_python_files():
    summary = format_summary(state(findings=(), files=()), None, STATS)
    assert NO_PYTHON_FILES in summary and "To be posted" not in summary


# --- the approval gate (9.2): check-environment ---------------------------------------------------------------------

# The rule shapes GitHub's "Get an environment" returns (seen on public repos, e.g. astral-sh/ruff, 2026-12-25).
REVIEWER = {"type": "User", "reviewer": {"login": "Himanshi0665", "id": 1}}
PROTECTED = {"name": "code-review", "can_admins_bypass": False, "protection_rules": [
    {"id": 1, "node_id": "x", "type": "required_reviewers", "prevent_self_review": False, "reviewers": [REVIEWER]},
    {"id": 2, "node_id": "y", "type": "branch_policy"}]}
CREATED_BY_A_RUN = {"name": "code-review", "can_admins_bypass": True, "protection_rules": [],
                    "deployment_branch_policy": None}


@pytest.mark.parametrize("environment, count", [
    (PROTECTED, 1),
    (CREATED_BY_A_RUN, 0),
    ({"name": "code-review", "protection_rules": [{"type": "wait_timer", "wait_timer": 5}]}, 0),
    ({"name": "code-review", "protection_rules": [{"type": "required_reviewers", "reviewers": []}]}, 0),
    ({"name": "code-review", "protection_rules": [{"type": "required_reviewers", "reviewers": [REVIEWER, REVIEWER]}]}, 2),
    ({"message": "Not Found"}, 0),
    ({"protection_rules": "not a list"}, 0),
    ([], 0),
])
def test_required_reviewer_count(environment, count):
    assert required_reviewer_count(environment) == count


def write_env(tmp_path, data):
    path = tmp_path / "environment.json"
    path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")
    return path


def test_check_environment_passes_with_a_reviewer(tmp_path):
    report = check_environment(write_env(tmp_path, PROTECTED))
    assert report == "Environment code-review: 1 required reviewer(s); administrators can bypass: no."


@pytest.mark.parametrize("data", [CREATED_BY_A_RUN, {"message": "Not Found"}, "not json", []])
def test_check_environment_fails_without_a_reviewer(tmp_path, data):
    with pytest.raises(PreparedFileError, match="nothing was posted|not JSON"):
        check_environment(write_env(tmp_path, data))


def test_check_environment_missing_file(tmp_path):
    with pytest.raises(PreparedFileError, match="Cannot read"):
        check_environment(tmp_path / "environment.json")


def test_check_environment_command(tmp_path, capsys):
    assert cli.main(["check-environment", str(write_env(tmp_path, PROTECTED))]) == 0
    assert "1 required reviewer(s)" in capsys.readouterr().out
    assert cli.main(["check-environment", str(write_env(tmp_path, CREATED_BY_A_RUN))]) == 1
    err = capsys.readouterr().err.strip()
    assert err.startswith("Error: Environment code-review has no required reviewers") and "\n" not in err
