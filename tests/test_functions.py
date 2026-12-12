from pathlib import Path
from textwrap import dedent

import pytest

from analysis_server.analyzers.code_reader import MAX_FILE_BYTES
from analysis_server.analyzers.functions import get_changed_functions
from analysis_server.errors import AnalysisError, PathSafetyError

FIXTURES = Path(__file__).parent / "fixtures"

NESTED = dedent(
    """\
    def outer():
        x = 1
        def inner():
            return x
        return inner
    """
)  # outer 1-5, inner 3-4

CLASS = dedent(
    """\
    class Cart:
        TAX = 0.1

        def total(self):
            return 1

        async def refresh(self):
            def helper():
                return 2
            return helper()

        class Item:
            def price(self):
                return 3

        if True:
            def maybe(self):
                return 4


    async def fetch():
        return 5
    """
)


def run(layout, source: str, lines: list[int], name: str = "mod.py"):
    (layout["repo"] / name).write_text(source)
    return get_changed_functions(layout["workspace"], "repo", name, lines)


def by_name(result) -> dict:
    return {f.qualified_name: f for f in result.functions}


# --- sample project -------------------------------------------------------------


def test_sample_project_maps_lines_to_functions():
    result = get_changed_functions(
        FIXTURES.resolve(), "sample_project", "pricing.py", [1, 7, 13, 14]
    )

    found = by_name(result)
    assert list(found) == ["apply_discount", "final_price"]
    assert (found["apply_discount"].start_line, found["apply_discount"].end_line) == (6, 8)
    assert found["apply_discount"].changed_lines == [7]
    assert (found["final_price"].start_line, found["final_price"].end_line) == (11, 14)
    assert found["final_price"].changed_lines == [13, 14]
    assert result.lines_outside_functions == [1]


def test_sample_project_other_file():
    result = get_changed_functions(FIXTURES.resolve(), "sample_project", "client.py", [10])

    (only,) = result.functions
    assert (only.name, only.kind, only.is_async) == ("fetch_price", "function", False)
    assert (only.start_line, only.end_line) == (8, 14)


# --- nested functions --------------------------------------------------------------


def test_nested_line_goes_to_innermost_only(layout):
    result = run(layout, NESTED, [4])

    (only,) = result.functions
    assert only.qualified_name == "outer.inner"
    assert only.name == "inner"
    assert only.kind == "function"
    assert (only.start_line, only.end_line, only.changed_lines) == (3, 4, [4])


def test_outer_lines_stay_with_outer(layout):
    result = run(layout, NESTED, [2, 4, 5])

    found = by_name(result)
    assert found["outer"].changed_lines == [2, 5]
    assert found["outer.inner"].changed_lines == [4]
    assert [f.qualified_name for f in result.functions] == ["outer", "outer.inner"]


def test_def_line_of_nested_function_belongs_to_it(layout):
    result = run(layout, NESTED, [3])

    assert [f.qualified_name for f in result.functions] == ["outer.inner"]


# --- methods ----------------------------------------------------------------------------


def test_method(layout):
    (only,) = run(layout, CLASS, [5]).functions

    assert (only.qualified_name, only.kind, only.is_async) == ("Cart.total", "method", False)
    assert (only.start_line, only.end_line) == (4, 5)


def test_async_method(layout):
    (only,) = run(layout, CLASS, [7]).functions

    assert (only.qualified_name, only.kind, only.is_async) == ("Cart.refresh", "method", True)
    assert (only.start_line, only.end_line) == (7, 10)


def test_async_function(layout):
    (only,) = run(layout, CLASS, [22]).functions

    assert (only.qualified_name, only.kind, only.is_async) == ("fetch", "function", True)


def test_function_inside_a_method_is_a_function(layout):
    (only,) = run(layout, CLASS, [9]).functions

    assert (only.qualified_name, only.kind, only.is_async) == ("Cart.refresh.helper", "function", False)


def test_method_of_nested_class(layout):
    (only,) = run(layout, CLASS, [14]).functions

    assert (only.qualified_name, only.kind) == ("Cart.Item.price", "method")


def test_def_inside_if_in_class_is_still_a_method(layout):
    (only,) = run(layout, CLASS, [18]).functions

    assert (only.qualified_name, only.kind) == ("Cart.maybe", "method")


# --- lines outside any function ---------------------------------------------------------------


def test_class_body_and_blank_lines_are_outside(layout):
    result = run(layout, CLASS, [1, 2, 3, 12, 16, 19])

    assert result.functions == []
    assert result.lines_outside_functions == [1, 2, 3, 12, 16, 19]


def test_file_with_no_functions(layout):
    result = run(layout, "import os\nX = 1\n", [1, 2])

    assert result.functions == []
    assert result.lines_outside_functions == [1, 2]


def test_mixed_inside_and_outside(layout):
    result = run(layout, CLASS, [2, 5, 22])

    assert [f.qualified_name for f in result.functions] == ["Cart.total", "fetch"]
    assert result.lines_outside_functions == [2]


# --- decorators and other details ------------------------------------------------------------------------


def test_decorator_lines_belong_to_the_function(layout):
    source = dedent(
        """\
        import functools

        @functools.lru_cache(
            maxsize=None,
        )
        @staticmethod
        def cached():
            return 1
        """
    )
    result = run(layout, source, [4])

    (only,) = result.functions
    assert (only.name, only.start_line, only.end_line, only.changed_lines) == ("cached", 3, 8, [4])
    assert run(layout, source, [2]).lines_outside_functions == [2]


def test_lambda_counts_as_its_enclosing_function(layout):
    source = "def f():\n    g = lambda: 1\n    return g\n\nh = lambda: 2\n"
    result = run(layout, source, [2, 5])

    assert [f.qualified_name for f in result.functions] == ["f"]
    assert result.lines_outside_functions == [5]


def test_duplicate_and_unsorted_lines(layout):
    result = run(layout, NESTED, [5, 2, 2, 5])

    assert result.functions[0].changed_lines == [2, 5]


def test_last_line_without_newline_is_valid(layout):
    result = run(layout, "def f():\n    return 1", [2])

    assert result.functions[0].changed_lines == [2]


def test_utf8_bom_file(layout):
    (layout["repo"] / "bom.py").write_bytes(b"\xef\xbb\xbfdef f():\n    return 1\n")

    result = get_changed_functions(layout["workspace"], "repo", "bom.py", [2])

    assert result.functions[0].name == "f"


def test_code_is_parsed_never_run(layout, tmp_path):
    marker = tmp_path / "ran.txt"
    source = (
        f"open({str(marker)!r}, 'w').write('ran')\n"
        "def f():\n"
        f"    open({str(marker)!r}, 'w').write('ran')\n"
        "f()\n"
    )
    result = run(layout, source, [3])

    assert result.functions[0].name == "f"
    assert not marker.exists()


# --- syntax errors and hard-to-parse files ------------------------------------------------------------


def test_syntax_error(layout):
    with pytest.raises(AnalysisError, match=r"Syntax error in 'mod\.py' at line 2"):
        run(layout, "x = 1\ndef f(:\n    pass\n", [1])


def test_indentation_error(layout):
    with pytest.raises(AnalysisError, match=r"Syntax error in 'mod\.py' at line 3"):
        run(layout, "def f():\n    x = 1\n      y = 2\n", [1])


def test_null_bytes(layout):
    (layout["repo"] / "nul.py").write_bytes(b"x = 1\x00\n")

    with pytest.raises(AnalysisError, match=r"Syntax error in 'nul\.py'"):
        get_changed_functions(layout["workspace"], "repo", "nul.py", [1])


def test_deeply_nested_code_does_not_crash(layout):
    with pytest.raises(AnalysisError, match="too deeply nested"):
        run(layout, "x = " + "-" * 200_000 + "1\n", [1])


def test_many_nested_functions(layout):
    depth = 90  # below Python's 100-level indentation limit
    source = "".join("    " * i + f"def f{i}():\n" for i in range(depth)) + "    " * depth + "pass\n"

    (only,) = run(layout, source, [depth + 1]).functions

    assert only.name == f"f{depth - 1}"
    assert only.qualified_name.count(".") == depth - 1


def test_non_utf8_file(layout):
    (layout["repo"] / "latin.py").write_bytes(b"x = '\xe9'\n")

    with pytest.raises(AnalysisError, match="not UTF-8"):
        get_changed_functions(layout["workspace"], "repo", "latin.py", [1])


def test_file_too_large(layout):
    (layout["repo"] / "big.py").write_bytes(b"#" * (MAX_FILE_BYTES + 1))

    with pytest.raises(AnalysisError, match="larger than"):
        get_changed_functions(layout["workspace"], "repo", "big.py", [1])


# --- input checks ---------------------------------------------------------------------------------


@pytest.mark.parametrize("lines", [[], [0], [-1], [1, 0], ["1"], [1.0], [True]])
def test_bad_lines(layout, lines):
    with pytest.raises(AnalysisError, match="(?i)line"):
        run(layout, NESTED, lines)


def test_line_past_end_of_file(layout):
    with pytest.raises(AnalysisError, match=r"Line 6 is past the end of 'mod\.py' \(5 lines\)"):
        run(layout, NESTED, [1, 6])


def test_only_py_files(layout):
    (layout["repo"] / "notes.txt").write_text("def f():\n    pass\n")

    with pytest.raises(AnalysisError, match=r"Only Python \(\.py\) files"):
        get_changed_functions(layout["workspace"], "repo", "notes.txt", [1])


def test_missing_file(layout):
    with pytest.raises(AnalysisError, match="File not found"):
        get_changed_functions(layout["workspace"], "repo", "nope.py", [1])


@pytest.mark.parametrize("file", ["../other-repo/x.py", "../../outside/x.py", "/etc/x.py", ".git/hook.py"])
def test_unsafe_paths(layout, file):
    with pytest.raises(AnalysisError):
        get_changed_functions(layout["workspace"], "repo", file, [1])


def test_symlink_outside_workspace(layout, make_symlink):
    (layout["outside"] / "secret.py").write_text("def secret():\n    return 'key'\n")
    make_symlink(layout["repo"] / "link.py", layout["outside"] / "secret.py")

    with pytest.raises(PathSafetyError):
        get_changed_functions(layout["workspace"], "repo", "link.py", [1])
