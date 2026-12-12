import subprocess
from pathlib import Path

import pytest

from analysis_server.analyzers import lint
from analysis_server.analyzers.lint import LINT_RULES, RUFF_TIMEOUT_SECONDS, run_lint
from analysis_server.errors import AnalysisError, PathSafetyError

FIXTURES = (Path(__file__).parent / "fixtures").resolve()

UNUSED_IMPORT = "import os\n"  # F401 on line 1
BARE_EXCEPT = "try:\n    pass\nexcept:\n    pass\n"  # E722 on line 3


def ids(result):
    return {(issue.file, issue.line, issue.code) for issue in result.issues}


def snapshot(folder: Path) -> dict[str, bytes]:
    """Every file under `folder` with its exact contents."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


# --- real ruff on the sample project ------------------------------------------


def test_finds_planted_issues_in_sample_project():
    result = run_lint(FIXTURES, "sample_project", ["client.py"])

    assert ids(result) == {("client.py", 3, "F401"), ("client.py", 13, "E722")}
    assert result.errors == []


def test_issue_details():
    result = run_lint(FIXTURES, "sample_project", ["client.py"])

    issue = next(i for i in result.issues if i.code == "F401")
    assert issue.name == "unused-import"
    assert issue.column == 8
    assert issue.end_line == 3
    assert "`os` imported but unused" in issue.message
    assert issue.url and issue.url.startswith("https://docs.astral.sh/ruff/rules/")


def test_clean_files_have_no_issues():
    result = run_lint(FIXTURES, "sample_project", ["db.py", "pricing.py"])
    assert result.issues == []


def test_no_style_or_security_rules(layout):
    # I001 (import order) is a ruff default style rule; S110 is a ruff security rule.
    # Neither is in our fixed rule list.
    (layout["repo"] / "style.py").write_text("import sys\nimport os\n\nprint(os, sys)\n")
    (layout["repo"] / "sec.py").write_text("try:\n    pass\nexcept Exception:\n    pass\n")

    result = run_lint(layout["workspace"], "repo", ["style.py", "sec.py"])

    assert result.issues == []
    assert LINT_RULES == "F,E4,E7,E9,B"


def test_bugbear_rule_is_on(layout):
    (layout["repo"] / "bug.py").write_text("def f(items=[]):\n    return items\n")

    result = run_lint(layout["workspace"], "repo", ["bug.py"])

    assert ids(result) == {("bug.py", 1, "B006")}


# --- safety: the reviewed repo cannot weaken the lint -------------------------


@pytest.mark.parametrize(
    "source",
    [
        "import os  # noqa\n",
        "import os  # noqa: F401\n",
        "# ruff: noqa\nimport os\n",
        "# ruff: noqa: F401\nimport os\n",
        "# flake8: noqa\nimport os\n",
        "import os  # ruff: ignore[F401]\n",
        "# ruff: file-ignore[F401]\nimport os\n",
        "# ruff: disable[F401]\nimport os\n# ruff: enable[F401]\n",
    ],
    ids=["noqa", "noqa-code", "ruff-noqa", "ruff-noqa-code", "flake8-noqa",
         "ruff-ignore", "ruff-file-ignore", "ruff-disable"],
)  # fmt: skip
def test_suppression_comments_do_not_hide_findings(layout, source):
    (layout["repo"] / "hidden.py").write_text(source)

    result = run_lint(layout["workspace"], "repo", ["hidden.py"])

    assert "F401" in {issue.code for issue in result.issues}


# Config attacks that work even though we pass --select (checked by experiment):
# per-file-ignores switches rules off for a file; force-exclude makes ruff skip it.
# (A plain `ignore = [...]` is already overridden by our --select, so it proves nothing.)
# Each attack in ruff.toml / .ruff.toml form, and in pyproject.toml form.
ATTACKS = {
    "per-file-ignores": (
        '[lint.per-file-ignores]\n"code.py" = ["F401", "E722"]\n',
        '[tool.ruff.lint.per-file-ignores]\n"code.py" = ["F401", "E722"]\n',
    ),
    "force-exclude": (
        'force-exclude = true\nextend-exclude = ["code.py"]\n',
        '[tool.ruff]\nforce-exclude = true\nextend-exclude = ["code.py"]\n',
    ),
}


def write_config(folder: Path, config_name: str, attack: str) -> None:
    ruff_form, pyproject_form = ATTACKS[attack]
    content = pyproject_form if config_name == "pyproject.toml" else ruff_form
    (folder / config_name).write_text(content)


@pytest.mark.parametrize("attack", list(ATTACKS))
@pytest.mark.parametrize("config_name", ["ruff.toml", ".ruff.toml", "pyproject.toml"])
def test_repo_config_is_ignored(layout, config_name, attack):
    write_config(layout["repo"], config_name, attack)
    (layout["repo"] / "code.py").write_text(UNUSED_IMPORT + BARE_EXCEPT)

    result = run_lint(layout["workspace"], "repo", ["code.py"])

    assert {issue.code for issue in result.issues} == {"F401", "E722"}


@pytest.mark.parametrize("attack", list(ATTACKS))
def test_parent_config_is_ignored(layout, attack):
    # A config ABOVE the workspace, like our own pyproject.toml above tests/fixtures.
    write_config(layout["workspace"].parent, "pyproject.toml", attack)
    (layout["repo"] / "code.py").write_text(UNUSED_IMPORT + BARE_EXCEPT)

    result = run_lint(layout["workspace"], "repo", ["code.py"])

    assert {issue.code for issue in result.issues} == {"F401", "E722"}


def test_user_level_config_is_ignored(layout, tmp_path, monkeypatch):
    # ruff looks for <config dir>/ruff/ruff.toml: %APPDATA% on Windows, XDG_CONFIG_HOME on Linux.
    config_home = tmp_path / "user-config"
    (config_home / "ruff").mkdir(parents=True)
    write_config(config_home / "ruff", "ruff.toml", "per-file-ignores")
    monkeypatch.setenv("APPDATA", str(config_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    (layout["repo"] / "code.py").write_text(UNUSED_IMPORT)

    result = run_lint(layout["workspace"], "repo", ["code.py"])

    assert ids(result) == {("code.py", 1, "F401")}


def test_ruff_writes_nothing_into_the_repo(layout):
    # A repo config asking ruff to fix files: it must not change anything.
    (layout["repo"] / "ruff.toml").write_text("fix = true\n")
    (layout["repo"] / "code.py").write_text(UNUSED_IMPORT + "x = 1\n")
    before = snapshot(layout["repo"])

    result = run_lint(layout["workspace"], "repo", ["code.py"])

    assert ids(result) == {("code.py", 1, "F401")}
    assert snapshot(layout["repo"]) == before  # no fixes, no new files
    assert not (layout["repo"] / ".ruff_cache").exists()


@pytest.mark.parametrize("name", ["-v.py", "@a.py"])
def test_option_like_and_argfile_names_are_treated_as_files(layout, name):
    # "-v.py" could be read as an option, "@a.py" as an argument file.
    (layout["repo"] / name).write_text(UNUSED_IMPORT)
    (layout["repo"] / "a.py").write_text("--fix\n")  # what "@a.py" would load if expanded

    result = run_lint(layout["workspace"], "repo", [name])

    assert ids(result) == {(name, 1, "F401")}


def test_command_has_all_safety_flags(monkeypatch):
    seen = {}

    def capture(*args, **kwargs):
        seen["command"] = args[0]
        seen["cwd"] = kwargs["cwd"]
        return subprocess.CompletedProcess(args[0], 0, stdout="[]", stderr="")

    monkeypatch.setattr(lint.subprocess, "run", capture)
    run_lint(FIXTURES, "sample_project", ["client.py"])

    command = seen["command"]
    for flag in ("--isolated", "--no-cache", "--no-fix", "--ignore-noqa"):
        assert flag in command
    assert command[command.index("--select") + 1] == "F,E4,E7,E9,B"
    assert command[-2:] == ["--", "client.py"]
    assert "--fix" not in command
    assert seen["cwd"] == FIXTURES / "sample_project"


# --- ruff errors ----------------------------------------------------------------


def test_syntax_error_file_goes_to_errors_and_others_still_linted(layout):
    (layout["repo"] / "broken.py").write_text("def f(:\n")
    (layout["repo"] / "code.py").write_text(UNUSED_IMPORT)

    result = run_lint(layout["workspace"], "repo", ["broken.py", "code.py"])

    assert ids(result) == {("code.py", 1, "F401")}
    assert len(result.errors) == 1  # one entry per file, even if ruff reports several
    assert result.errors[0].file == "broken.py"
    assert result.errors[0].reason.startswith("syntax error:")


def fake_run(returncode=0, stdout="", stderr=""):
    def _run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], returncode, stdout=stdout, stderr=stderr)

    return _run


def test_unexpected_exit_code(monkeypatch):
    monkeypatch.setattr(lint.subprocess, "run", fake_run(returncode=2, stderr="error: bad option"))
    with pytest.raises(AnalysisError, match="exit code 2: error: bad option"):
        run_lint(FIXTURES, "sample_project", ["client.py"])


def test_invalid_json(monkeypatch):
    monkeypatch.setattr(lint.subprocess, "run", fake_run(stdout="not json"))
    with pytest.raises(AnalysisError, match="valid JSON"):
        run_lint(FIXTURES, "sample_project", ["client.py"])


def test_timeout(monkeypatch):
    def too_slow(*args, **kwargs):
        assert kwargs["timeout"] == RUFF_TIMEOUT_SECONDS == 60
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(lint.subprocess, "run", too_slow)
    with pytest.raises(AnalysisError, match="timed out after 60s"):
        run_lint(FIXTURES, "sample_project", ["client.py"])


# --- input checks (before ruff runs) --------------------------------------------


def test_empty_file_list():
    with pytest.raises(AnalysisError, match="at least one file"):
        run_lint(FIXTURES, "sample_project", [])


def test_non_python_file_rejected():
    with pytest.raises(AnalysisError, match=r"Only Python \(\.py\) files"):
        run_lint(FIXTURES, "sample_project", ["README.md"])


def test_missing_file():
    with pytest.raises(AnalysisError, match="not found"):
        run_lint(FIXTURES, "sample_project", ["nope.py"])


def test_outside_path_rejected_before_ruff_runs(layout, monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("ruff must not run for an unsafe path")

    monkeypatch.setattr(lint.subprocess, "run", must_not_run)
    (layout["outside"] / "evil.py").write_text(UNUSED_IMPORT)
    with pytest.raises(PathSafetyError):
        run_lint(layout["workspace"], "repo", ["../../outside/evil.py"])


def test_symlink_outside_rejected(layout, make_symlink):
    (layout["outside"] / "evil.py").write_text(UNUSED_IMPORT)
    make_symlink(layout["repo"] / "link.py", layout["outside"] / "evil.py")
    with pytest.raises(PathSafetyError):
        run_lint(layout["workspace"], "repo", ["link.py"])
