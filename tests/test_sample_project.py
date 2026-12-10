"""Sanity checks for the sample project fixture. Its code is parsed, never run."""

import ast
from pathlib import Path

import pytest

SAMPLE_PROJECT = Path(__file__).parent / "fixtures" / "sample_project"
SAMPLE_FILES = sorted(SAMPLE_PROJECT.rglob("*.py"))


def test_sample_project_has_expected_files():
    names = {path.relative_to(SAMPLE_PROJECT).as_posix() for path in SAMPLE_FILES}
    assert names == {"client.py", "db.py", "pricing.py", "tests/test_pricing.py"}
    assert (SAMPLE_PROJECT / "README.md").is_file()


@pytest.mark.parametrize("path", SAMPLE_FILES, ids=lambda p: p.name)
def test_sample_file_is_valid_python(path):
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
