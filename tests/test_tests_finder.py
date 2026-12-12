from pathlib import Path
from textwrap import dedent

import pytest

from analysis_server.analyzers import tests_finder as finder_module
from analysis_server.analyzers.tests_finder import find_tests_for, is_test_file
from analysis_server.errors import AnalysisError, PathSafetyError

FIXTURES = Path(__file__).parent / "fixtures"
TEST_CALL = "from app import target\n\n\ndef test_target():\n    assert target() == 1\n"  # call at line 5


def write(base: Path, relative: str, source: str) -> Path:
    path = base / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path


def scan(layout, name: str = "target"):
    return find_tests_for(layout["workspace"], "repo", name)


def kinds(result) -> list[tuple[str, int, str]]:
    return [(r.file, r.line, r.kind) for r in result.references]


# --- sample project (the "Done when") ----------------------------------------------------------------


def test_sample_project_tested_function():
    result = find_tests_for(FIXTURES.resolve(), "sample_project", "apply_discount")

    assert result.has_tests is True
    assert kinds(result) == [
        ("tests/test_pricing.py", 1, "import"),
        ("tests/test_pricing.py", 5, "call"),
        ("tests/test_pricing.py", 9, "call"),
    ]
    assert [r.test_function for r in result.references] == [
        None,
        "test_apply_discount",
        "test_apply_zero_discount",
    ]
    assert result.test_files_scanned == 1
    assert (result.errors, result.truncated) == ([], False)


@pytest.mark.parametrize("name", ["find_user", "fetch_price", "final_price"])
def test_sample_project_untested_functions(name):
    # final_price is called in pricing.py, but that is not a test file.
    result = find_tests_for(FIXTURES.resolve(), "sample_project", name)

    assert result.has_tests is False
    assert result.references == []


# --- which files are test files -------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative",
    ["test_x.py", "x_test.py", "tests/helpers.py", "tests/conftest.py", "tests/unit/deep.py",
     "test/x.py", "pkg/test/x.py", "Tests/X.py", "TEST_x.py", "pkg/test_x.py"],
)
def test_is_test_file(relative):
    assert is_test_file(relative) is True


@pytest.mark.parametrize(
    "relative",
    ["pricing.py", "testing_utils.py", "contest.py", "latest.py", "tests.py", "test.py",
     "tests/notes.txt", "pkg/mytests/x.py", "testsuite/x.py"],
)
def test_is_not_test_file(relative):
    assert is_test_file(relative) is False


@pytest.mark.parametrize("relative", ["test_a.py", "a_test.py", "tests/a.py", "test/a.py", "src/tests/unit/a.py"])
def test_found_in_each_kind_of_test_file(layout, relative):
    write(layout["repo"], relative, TEST_CALL)

    result = scan(layout)

    assert result.has_tests is True
    assert kinds(result)[-1] == (relative, 5, "call")


def test_test_folder_singular_is_scanned(layout):
    # test/ (singular) is an addition to the spec's patterns, approved in 1.6.
    write(layout["repo"], "test/check_target.py", TEST_CALL)

    result = scan(layout)

    assert result.has_tests is True
    assert result.test_files_scanned == 1


def test_calls_outside_test_files_do_not_count(layout):
    write(layout["repo"], "app.py", "def target():\n    return 1\n\ntarget()\n")
    write(layout["repo"], "testing_utils.py", "from app import target\ntarget()\n")

    result = scan(layout)

    assert result.has_tests is False
    assert result.test_files_scanned == 0


# --- kinds of reference --------------------------------------------------------------------------


def test_method_and_module_calls(layout):
    source = dedent(
        """\
        import app

        class TestCart:
            def test_total(self, cart):
                assert cart.target() == 1

            def test_module(self):
                app.target()
        """
    )
    write(layout["repo"], "tests/test_cart.py", source)

    result = scan(layout)

    assert kinds(result) == [("tests/test_cart.py", 5, "call"), ("tests/test_cart.py", 8, "call")]
    assert [r.test_function for r in result.references] == ["TestCart.test_total", "TestCart.test_module"]


def test_reference_without_call_counts(layout):
    source = "import pytest\nfrom app import target\n\ndef test_it():\n    fn = target\n    assert fn() == 1\n"
    write(layout["repo"], "tests/test_ref.py", source)

    result = scan(layout)

    assert result.has_tests is True
    assert kinds(result) == [("tests/test_ref.py", 2, "import"), ("tests/test_ref.py", 5, "reference")]


def test_call_is_not_also_counted_as_reference(layout):
    write(layout["repo"], "tests/test_a.py", "def test_a():\n    target()\n    obj.target()\n")

    assert [r.kind for r in scan(layout).references] == ["call", "call"]


def test_import_alone_is_not_a_test(layout):
    write(layout["repo"], "tests/test_a.py", "from app import target\n\ndef test_other():\n    assert True\n")

    result = scan(layout)

    assert result.has_tests is False
    assert kinds(result) == [("tests/test_a.py", 1, "import")]


def test_aliased_import_is_followed(layout):
    source = "from app import target as t\n\ndef test_alias():\n    assert t() == 1\n"
    write(layout["repo"], "tests/test_alias.py", source)

    result = scan(layout)

    assert result.has_tests is True
    assert kinds(result) == [("tests/test_alias.py", 1, "import"), ("tests/test_alias.py", 4, "call")]


def test_comments_strings_patch_and_longer_names_do_not_count(layout):
    source = dedent(
        """\
        from unittest import mock

        # target() is tested elsewhere
        def test_other():
            s = "target()"
            with mock.patch("app.target"):
                target_v2()
                targets = 1
                target = 2
        """
    )
    write(layout["repo"], "tests/test_a.py", source)

    result = scan(layout)

    assert result.has_tests is False
    assert result.references == []


def test_module_level_reference(layout):
    write(layout["repo"], "tests/conftest.py", "from app import target\nFIXTURE = target()\n")

    (only,) = [r for r in scan(layout).references if r.kind == "call"]
    assert (only.file, only.line, only.test_function) == ("tests/conftest.py", 2, None)


# --- errors and safety ----------------------------------------------------------------------------


def test_syntax_error_file_is_reported_and_others_scanned(layout):
    write(layout["repo"], "tests/test_broken.py", "def test_x(:\n    target()\n")
    write(layout["repo"], "tests/test_good.py", TEST_CALL)

    result = scan(layout)

    assert result.has_tests is True
    (error,) = result.errors
    assert error.file == "tests/test_broken.py"
    assert error.reason.startswith("syntax error at line 1")
    assert result.test_files_scanned == 2


def test_broken_non_test_file_is_not_reported(layout):
    write(layout["repo"], "broken.py", "def f(:\n")

    assert scan(layout).errors == []


def test_files_are_parsed_never_run(layout, tmp_path):
    marker = tmp_path / "ran.txt"
    write(layout["repo"], "tests/test_evil.py", f"open({str(marker)!r}, 'w').write('ran')\ntarget()\n")

    assert scan(layout).has_tests is True
    assert not marker.exists()


@pytest.mark.parametrize("folder", [".venv/lib/tests", "venv/tests", "node_modules/pkg/tests", ".git/tests"])
def test_skipped_folders(layout, folder):
    write(layout["repo"], f"{folder}/test_lib.py", TEST_CALL)

    result = scan(layout)

    assert result.has_tests is False
    assert result.test_files_scanned == 0


def test_junction_to_outside_is_not_followed(layout, make_junction):
    write(layout["outside"], "suite/test_leak.py", TEST_CALL)
    make_junction(layout["repo"] / "tests", layout["outside"] / "suite")

    result = scan(layout)

    assert result.has_tests is False
    assert result.test_files_scanned == 0


def test_symlinked_test_file_is_skipped(layout, make_symlink):
    leak = write(layout["outside"], "test_leak.py", TEST_CALL)
    make_symlink(layout["repo"] / "test_leak.py", leak)

    assert scan(layout).has_tests is False


def test_file_limit_counts_test_files_only(layout, monkeypatch):
    monkeypatch.setattr(finder_module, "MAX_FILES", 2)
    for n in range(4):
        write(layout["repo"], f"tests/test_{n}.py", TEST_CALL)

    result = scan(layout)

    assert result.truncated is True
    assert result.test_files_scanned == 2


def test_exactly_at_file_limit_is_not_truncated(layout, monkeypatch):
    monkeypatch.setattr(finder_module, "MAX_FILES", 2)
    for n in range(2):
        write(layout["repo"], f"tests/test_{n}.py", TEST_CALL)

    result = scan(layout)

    assert result.truncated is False
    assert result.test_files_scanned == 2


# --- input checks ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["", "a.b", "Cart.total", "1x", "foo()", "class", None])
def test_bad_function_names(layout, name):
    with pytest.raises(AnalysisError, match="plain Python name"):
        find_tests_for(layout["workspace"], "repo", name)


@pytest.mark.parametrize("repo_dir", ["", ".", "..", "../outside", "nope"])
def test_bad_repo_dir(layout, repo_dir):
    with pytest.raises(AnalysisError):
        find_tests_for(layout["workspace"], repo_dir, "target")


def test_repo_dir_symlink_outside(layout, make_symlink):
    make_symlink(layout["workspace"] / "linked-repo", layout["outside"])

    with pytest.raises(PathSafetyError):
        find_tests_for(layout["workspace"], "linked-repo", "target")
