from pathlib import Path
from textwrap import dedent

import pytest

from analysis_server.analyzers import callers as callers_module
from analysis_server.analyzers.callers import find_callers
from analysis_server.analyzers.code_reader import MAX_FILE_BYTES
from analysis_server.errors import AnalysisError, PathSafetyError

FIXTURES = Path(__file__).parent / "fixtures"
CALL = "import x\n\ndef user():\n    target()\n"  # one direct call of target, at line 4


def write(repo: Path, relative: str, source: str) -> Path:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path


def scan(layout, name: str = "target"):
    return find_callers(layout["workspace"], "repo", name)


def places(result) -> list[tuple[str, int]]:
    return [(c.file, c.line) for c in result.callers]


# --- sample project -------------------------------------------------------------------------------


def test_sample_project_fetch_price():
    result = find_callers(FIXTURES.resolve(), "sample_project", "fetch_price")

    (only,) = result.callers
    assert (only.file, only.line, only.column) == ("pricing.py", 13, 13)
    assert (only.call_type, only.caller_function) == ("direct", "final_price")
    assert result.files_scanned == 4
    assert result.errors == []
    assert result.truncated is False


def test_sample_project_apply_discount_including_tests():
    result = find_callers(FIXTURES.resolve(), "sample_project", "apply_discount")

    assert places(result) == [
        ("pricing.py", 14),
        ("tests/test_pricing.py", 5),
        ("tests/test_pricing.py", 9),
    ]
    assert [c.caller_function for c in result.callers] == [
        "final_price",
        "test_apply_discount",
        "test_apply_zero_discount",
    ]


def test_sample_project_no_callers():
    result = find_callers(FIXTURES.resolve(), "sample_project", "find_user")

    assert result.callers == []
    assert result.files_scanned == 4


# --- direct and method calls --------------------------------------------------------------------


def test_direct_call(layout):
    write(layout["repo"], "a.py", CALL)

    (only,) = scan(layout).callers
    assert (only.file, only.line, only.column, only.call_type) == ("a.py", 4, 5, "direct")
    assert only.caller_function == "user"


def test_method_calls(layout):
    source = dedent(
        """\
        import client

        class Cart:
            def target(self):
                return 1

            def total(self):
                return self.target()

        def use(cart):
            cart.target()
            client.api.target()
        """
    )
    write(layout["repo"], "cart.py", source)

    result = scan(layout)

    assert places(result) == [("cart.py", 8), ("cart.py", 11), ("cart.py", 12)]
    assert {c.call_type for c in result.callers} == {"attribute"}
    assert [c.caller_function for c in result.callers] == ["Cart.total", "use", "use"]


def test_calls_in_several_files_are_sorted(layout):
    write(layout["repo"], "z.py", CALL)
    write(layout["repo"], "pkg/b.py", "target(); target()\n")

    result = scan(layout)

    assert [(c.file, c.line, c.column) for c in result.callers] == [
        ("pkg/b.py", 1, 1),
        ("pkg/b.py", 1, 11),
        ("z.py", 4, 5),
    ]


def test_module_level_and_nested_calls(layout):
    source = "target()\n\ndef outer():\n    def inner():\n        target()\n    return inner\n"
    write(layout["repo"], "m.py", source)

    result = scan(layout)

    assert [(c.line, c.caller_function) for c in result.callers] == [(1, None), (5, "outer.inner")]


def test_recursive_call_counts(layout):
    write(layout["repo"], "r.py", "def target(n):\n    return target(n - 1) if n else 0\n")

    (only,) = scan(layout).callers
    assert (only.line, only.caller_function) == (2, "target")


# --- not calls ------------------------------------------------------------------------------------


def test_no_callers(layout):
    write(layout["repo"], "a.py", "def other():\n    return 1\n")

    result = scan(layout)

    assert result.callers == []
    assert result.files_scanned == 3  # app.py, pkg/util.py, a.py


def test_definition_import_reference_and_text_are_not_calls(layout):
    source = dedent(
        """\
        from lib import target
        import target as t

        def target():
            pass

        handler = target
        results = map(target, [1])
        x.target = 1
        # target() in a comment
        s = "target()"
        other_target()
        targets()
        """
    )
    write(layout["repo"], "a.py", source)

    assert scan(layout).callers == []


# --- files with errors ----------------------------------------------------------------------------


def test_syntax_error_file_is_reported_and_others_scanned(layout):
    write(layout["repo"], "broken.py", "def f(:\n    target()\n")
    write(layout["repo"], "good.py", CALL)

    result = scan(layout)

    assert places(result) == [("good.py", 4)]
    (error,) = result.errors
    assert error.file == "broken.py"
    assert error.reason.startswith("syntax error at line 1")


def test_unreadable_files_are_reported(layout):
    (layout["repo"] / "latin.py").write_bytes(b"x = '\xe9'\n")
    (layout["repo"] / "nul.py").write_bytes(b"target()\x00\n")
    (layout["repo"] / "big.py").write_bytes(b"#" * (MAX_FILE_BYTES + 1))
    write(layout["repo"], "deep.py", "x = " + "-" * 200_000 + "1\n")

    result = scan(layout)

    reasons = {e.file: e.reason for e in result.errors}
    assert reasons["latin.py"] == "file is not UTF-8 text"
    assert reasons["nul.py"].startswith("syntax error")
    assert reasons["big.py"] == f"file is larger than {MAX_FILE_BYTES} bytes"
    assert reasons["deep.py"] == "file is too deeply nested to analyze"
    assert result.callers == []


def test_files_are_parsed_never_run(layout, tmp_path):
    marker = tmp_path / "ran.txt"
    write(layout["repo"], "evil.py", f"open({str(marker)!r}, 'w').write('ran')\ntarget()\n")

    assert places(scan(layout)) == [("evil.py", 2)]
    assert not marker.exists()


# --- skipped folders ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "folder",
    [".git", ".venv", ".tox", "__pycache__", "venv", "env", "node_modules", "build", "dist",
     "site-packages", "workspace", "lib/site-packages", "Build"],
)
def test_skipped_folders(layout, folder):
    write(layout["repo"], f"{folder}/hidden.py", CALL)

    result = scan(layout)

    assert result.callers == []
    assert result.files_scanned == 2  # app.py and pkg/util.py only


def test_folder_with_pyvenv_cfg_is_skipped(layout):
    write(layout["repo"], "my_env/pyvenv.cfg", "home = x\n")
    write(layout["repo"], "my_env/Lib/mod.py", CALL)

    assert scan(layout).callers == []


def test_only_py_files_are_scanned(layout):
    write(layout["repo"], "notes.txt", CALL)
    write(layout["repo"], "script.pyw", CALL)

    assert scan(layout).callers == []


# --- links must not lead outside -----------------------------------------------------------------


def test_junction_to_outside_is_not_followed(layout, make_junction):
    # os.walk(followlinks=False) DOES walk into Windows junctions; find_callers must not.
    write(layout["outside"], "secret_pkg/leak.py", CALL)
    make_junction(layout["repo"] / "linked", layout["outside"] / "secret_pkg")

    result = scan(layout)

    assert result.callers == []
    assert result.files_scanned == 2


def test_junction_inside_repo_is_not_followed(layout, make_junction):
    # Tests the junction check on its own: these files resolve inside the repo,
    # so only the junction check stops them from being counted twice.
    write(layout["repo"], "pkg/calls.py", CALL)
    make_junction(layout["repo"] / "alias", layout["repo"] / "pkg")

    result = scan(layout)

    assert places(result) == [("pkg/calls.py", 4)]
    assert result.files_scanned == 3


def test_symlinked_folder_to_outside_is_not_followed(layout, make_symlink):
    write(layout["outside"], "secret_pkg/leak.py", CALL)
    make_symlink(layout["repo"] / "linked", layout["outside"] / "secret_pkg")

    assert scan(layout).callers == []


def test_symlinked_file_is_skipped(layout, make_symlink):
    leak = write(layout["outside"], "leak.py", CALL)
    make_symlink(layout["repo"] / "leak.py", leak)

    result = scan(layout)

    assert result.callers == []
    assert result.files_scanned == 2


def test_symlinked_file_inside_repo_is_also_skipped(layout, make_symlink):
    real = write(layout["repo"], "real.py", CALL)
    make_symlink(layout["repo"] / "alias.py", real)

    assert places(scan(layout)) == [("real.py", 4)]  # counted once, not twice


# --- file limit -----------------------------------------------------------------------------------


def test_file_limit_sets_truncated(layout, monkeypatch):
    monkeypatch.setattr(callers_module, "MAX_FILES", 3)
    for n in range(5):
        write(layout["repo"], f"m{n}.py", CALL)

    result = scan(layout)

    assert result.truncated is True
    assert result.files_scanned == 3


def test_exactly_at_file_limit_is_not_truncated(layout, monkeypatch):
    monkeypatch.setattr(callers_module, "MAX_FILES", 2)  # the repo has exactly 2 .py files

    result = scan(layout)

    assert result.truncated is False
    assert result.files_scanned == 2


# --- input checks ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["", "a.b", "Cart.total", "1x", "foo()", "foo bar", "def", None, 3])
def test_bad_function_names(layout, name):
    with pytest.raises(AnalysisError, match="plain Python name"):
        find_callers(layout["workspace"], "repo", name)


@pytest.mark.parametrize("repo_dir", ["", ".", "..", "../outside", "nope"])
def test_bad_repo_dir(layout, repo_dir):
    with pytest.raises(AnalysisError):
        find_callers(layout["workspace"], repo_dir, "target")


def test_repo_dir_symlink_outside(layout, make_symlink):
    make_symlink(layout["workspace"] / "linked-repo", layout["outside"])

    with pytest.raises(PathSafetyError):
        find_callers(layout["workspace"], "linked-repo", "target")
