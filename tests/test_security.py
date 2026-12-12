import subprocess
from pathlib import Path

import pytest

from analysis_server.analyzers import security
from analysis_server.analyzers.security import BANDIT_TIMEOUT_SECONDS, run_security_scan
from analysis_server.errors import AnalysisError, PathSafetyError

FIXTURES = (Path(__file__).parent / "fixtures").resolve()

SQL_INJECTION = 'def q(conn, name):\n    return conn.execute(f"SELECT * FROM t WHERE n = {name}")\n'


def ids(result):
    return {(issue.file, issue.line, issue.test_id) for issue in result.issues}


# --- real bandit on the sample project ---------------------------------------


def test_finds_planted_issues_in_sample_project():
    result = run_security_scan(FIXTURES, "sample_project", ["db.py", "client.py"])

    assert ids(result) == {("db.py", 8, "B608"), ("client.py", 10, "B113")}
    assert result.errors == []


def test_sql_injection_details():
    result = run_security_scan(FIXTURES, "sample_project", ["db.py"])

    [issue] = result.issues
    assert issue.test_name == "hardcoded_sql_expressions"
    assert issue.severity == "medium"
    assert issue.confidence == "low"  # low confidence: we must not filter it out
    assert issue.cwe_id == 89
    assert "SQL injection" in issue.message
    assert "SELECT id, name, email" in issue.code


def test_clean_file_has_no_issues():
    result = run_security_scan(FIXTURES, "sample_project", ["pricing.py"])
    assert result.issues == []


def test_duplicate_and_equivalent_paths_scanned_once():
    result = run_security_scan(FIXTURES, "sample_project", ["db.py", "./db.py", "tests/../db.py"])
    assert ids(result) == {("db.py", 8, "B608")}


# --- bandit errors ------------------------------------------------------------


def test_syntax_error_file_goes_to_errors_and_others_still_scanned(layout):
    (layout["repo"] / "broken.py").write_text("def f(:\n")
    (layout["repo"] / "sql.py").write_text(SQL_INJECTION)

    result = run_security_scan(layout["workspace"], "repo", ["broken.py", "sql.py"])

    assert ids(result) == {("sql.py", 2, "B608")}
    assert [(e.file, e.reason) for e in result.errors] == [
        ("broken.py", "syntax error while parsing AST from file")
    ]


def fake_run(returncode=0, stdout="", stderr=""):
    def _run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], returncode, stdout=stdout, stderr=stderr)

    return _run


def test_unexpected_exit_code(monkeypatch):
    monkeypatch.setattr(
        security.subprocess, "run", fake_run(returncode=2, stderr="usage: bandit ...\nerror: boom")
    )
    # (?s): the stderr tail spans lines, so "." must also match newlines.
    with pytest.raises(AnalysisError, match="(?s)exit code 2: .*error: boom"):
        run_security_scan(FIXTURES, "sample_project", ["db.py"])


def test_invalid_json(monkeypatch):
    monkeypatch.setattr(security.subprocess, "run", fake_run(stdout="not json at all"))
    with pytest.raises(AnalysisError, match="valid JSON"):
        run_security_scan(FIXTURES, "sample_project", ["db.py"])


def test_timeout(monkeypatch):
    def too_slow(*args, **kwargs):
        assert kwargs["timeout"] == BANDIT_TIMEOUT_SECONDS == 60
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(security.subprocess, "run", too_slow)
    with pytest.raises(AnalysisError, match="timed out after 60s"):
        run_security_scan(FIXTURES, "sample_project", ["db.py"])


# --- safety: the reviewed repo cannot hide findings or inject options ---------


def test_nosec_comment_does_not_hide_findings(layout):
    (layout["repo"] / "hidden.py").write_text(SQL_INJECTION.rstrip("\n") + "  # nosec\n")

    result = run_security_scan(layout["workspace"], "repo", ["hidden.py"])

    assert ids(result) == {("hidden.py", 2, "B608")}


def test_repo_bandit_config_is_ignored(layout):
    (layout["repo"] / ".bandit").write_text("[bandit]\nskips: B608\n")
    (layout["repo"] / "sql.py").write_text(SQL_INJECTION)

    result = run_security_scan(layout["workspace"], "repo", ["sql.py"])

    assert ids(result) == {("sql.py", 2, "B608")}


def test_option_like_file_name_is_treated_as_a_file(layout):
    # Without "--", bandit would read "-v.py" as an option (argument injection).
    (layout["repo"] / "-v.py").write_text(SQL_INJECTION)

    result = run_security_scan(layout["workspace"], "repo", ["-v.py"])

    assert ids(result) == {("-v.py", 2, "B608")}


def test_command_never_uses_recursive_or_config_flags(monkeypatch):
    seen = {}

    def capture(*args, **kwargs):
        seen["command"] = args[0]
        seen["cwd"] = kwargs["cwd"]
        return subprocess.CompletedProcess(args[0], 0, stdout='{"results": [], "errors": []}', stderr="")

    monkeypatch.setattr(security.subprocess, "run", capture)
    run_security_scan(FIXTURES, "sample_project", ["db.py"])

    command = seen["command"]
    assert "--ignore-nosec" in command
    assert command[-2:] == ["--", "db.py"]
    assert not {"-r", "--recursive", "-c", "--configfile", "--ini"} & set(command)
    assert seen["cwd"] == FIXTURES / "sample_project"


# --- input checks (before bandit runs) ----------------------------------------


def test_empty_file_list():
    with pytest.raises(AnalysisError, match="at least one file"):
        run_security_scan(FIXTURES, "sample_project", [])


def test_non_python_file_rejected():
    with pytest.raises(AnalysisError, match=r"Only Python \(\.py\) files"):
        run_security_scan(FIXTURES, "sample_project", ["README.md"])


def test_missing_file():
    with pytest.raises(AnalysisError, match="not found"):
        run_security_scan(FIXTURES, "sample_project", ["nope.py"])


def test_outside_path_rejected_before_bandit_runs(layout, monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("bandit must not run for an unsafe path")

    monkeypatch.setattr(security.subprocess, "run", must_not_run)
    (layout["outside"] / "evil.py").write_text(SQL_INJECTION)
    with pytest.raises(PathSafetyError):
        run_security_scan(layout["workspace"], "repo", ["../../outside/evil.py"])


def test_symlink_outside_rejected(layout, make_symlink):
    (layout["outside"] / "evil.py").write_text(SQL_INJECTION)
    make_symlink(layout["repo"] / "link.py", layout["outside"] / "evil.py")
    with pytest.raises(PathSafetyError):
        run_security_scan(layout["workspace"], "repo", ["link.py"])
