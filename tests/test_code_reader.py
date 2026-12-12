from pathlib import Path

import pytest

from analysis_server.analyzers.code_reader import MAX_FILE_BYTES, MAX_LINES, read_code
from analysis_server.errors import AnalysisError, PathSafetyError

FIXTURES = Path(__file__).parent / "fixtures"


def write_lines(path: Path, count: int) -> None:
    path.write_text("".join(f"line {n}\n" for n in range(1, count + 1)))


# --- normal reads ------------------------------------------------------------


def test_reads_whole_small_file(layout):
    result = read_code(layout["workspace"], "repo", "pkg/util.py")

    assert result.file == "pkg/util.py"
    assert (result.start_line, result.end_line, result.total_lines) == (1, 2, 2)
    assert result.content == "def f():\n    return 1\n"
    assert result.truncated is False


def test_reads_a_line_range(layout):
    write_lines(layout["repo"] / "big.py", 50)

    result = read_code(layout["workspace"], "repo", "big.py", start_line=10, end_line=12)

    assert result.content == "line 10\nline 11\nline 12\n"
    assert (result.start_line, result.end_line, result.total_lines) == (10, 12, 50)
    assert result.truncated is False


def test_end_line_past_file_end_is_clamped(layout):
    write_lines(layout["repo"] / "big.py", 5)

    result = read_code(layout["workspace"], "repo", "big.py", start_line=4, end_line=99)

    assert result.end_line == 5
    assert result.content == "line 4\nline 5\n"
    assert result.truncated is False


def test_reads_sample_project_fixture():
    # The SQL-injection line planted in Sub-phase 0.4 (db.py line 8).
    result = read_code(FIXTURES.resolve(), "sample_project", "db.py", start_line=8, end_line=8)

    assert "SELECT id, name, email FROM users" in result.content


def test_empty_file(layout):
    (layout["repo"] / "empty.py").write_text("")

    result = read_code(layout["workspace"], "repo", "empty.py")

    assert (result.start_line, result.end_line, result.total_lines) == (1, 0, 0)
    assert result.content == ""


# --- line limit --------------------------------------------------------------


def test_no_end_line_is_cut_at_max_lines(layout):
    write_lines(layout["repo"] / "big.py", 250)

    result = read_code(layout["workspace"], "repo", "big.py")

    assert result.end_line == MAX_LINES == 200
    assert result.content.count("\n") == MAX_LINES
    assert result.truncated is True
    assert result.total_lines == 250


def test_long_range_is_cut_at_max_lines(layout):
    write_lines(layout["repo"] / "big.py", 400)

    result = read_code(layout["workspace"], "repo", "big.py", start_line=10, end_line=300)

    assert (result.start_line, result.end_line) == (10, 10 + MAX_LINES - 1)
    assert result.content.startswith("line 10\n")
    assert result.truncated is True


def test_exactly_max_lines_is_not_truncated(layout):
    write_lines(layout["repo"] / "big.py", MAX_LINES)

    result = read_code(layout["workspace"], "repo", "big.py")

    assert result.end_line == MAX_LINES
    assert result.truncated is False


# --- bad input and bad files -------------------------------------------------


def test_missing_file(layout):
    with pytest.raises(AnalysisError, match="not found"):
        read_code(layout["workspace"], "repo", "missing.py")


def test_start_line_past_end(layout):
    with pytest.raises(AnalysisError, match="past the end"):
        read_code(layout["workspace"], "repo", "app.py", start_line=5)


@pytest.mark.parametrize(("start", "end"), [(0, None), (-3, None), (5, 4)])
def test_bad_line_numbers(layout, start, end):
    with pytest.raises(AnalysisError, match="start_line|end_line"):
        read_code(layout["workspace"], "repo", "app.py", start_line=start, end_line=end)


def test_file_too_large(layout):
    (layout["repo"] / "huge.py").write_text("x" * (MAX_FILE_BYTES + 1))
    with pytest.raises(AnalysisError, match="larger than"):
        read_code(layout["workspace"], "repo", "huge.py")


def test_binary_file(layout):
    (layout["repo"] / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x00")
    with pytest.raises(AnalysisError, match="not UTF-8"):
        read_code(layout["workspace"], "repo", "image.png")


# --- path safety through read_code -------------------------------------------


def test_read_code_rejects_dotdot(layout):
    with pytest.raises(PathSafetyError):
        read_code(layout["workspace"], "repo", "../../outside/secret.txt")


def test_read_code_rejects_repo_outside_workspace(layout):
    with pytest.raises(PathSafetyError):
        read_code(layout["workspace"], "../outside", "secret.txt")


def test_read_code_rejects_git_config(layout):
    with pytest.raises(PathSafetyError, match=r"\.git"):
        read_code(layout["workspace"], "repo", ".git/config")


def test_read_code_rejects_symlink_outside(layout, make_symlink):
    make_symlink(layout["repo"] / "link.txt", layout["outside"] / "secret.txt")
    with pytest.raises(PathSafetyError):
        read_code(layout["workspace"], "repo", "link.txt")
