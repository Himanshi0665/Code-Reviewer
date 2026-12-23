"""README.md (8.2) and docs/demo_script.md (8.5) must not overclaim: every count they give as "N of M", with its
percentage if any, must appear in evals/RESULTS.md exactly. Whitespace and bold markers are ignored, so a line break
inside a figure is fine."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIGURE = re.compile(r"\b\d+ of \d+(?: \((?:\d+%|n/a)\))?")


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", ""))


def figures(text: str) -> list[str]:
    return FIGURE.findall(normalized(text))


@pytest.mark.parametrize("doc", ["README.md", "docs/demo_script.md"])
def test_every_figure_is_in_results_md(doc):
    found = figures((ROOT / doc).read_text(encoding="utf-8"))
    results = normalized((ROOT / "evals" / "RESULTS.md").read_text(encoding="utf-8"))

    assert found, f"{doc} gives no figures"
    missing = [figure for figure in found if figure not in results]
    assert not missing, f"{doc} figures not in RESULTS.md: {missing}"


def test_figures_keep_the_percentage_across_a_line_break():
    assert figures("found **7 of\n10 (70%)** and 3 of 4") == ["7 of 10 (70%)", "3 of 4"]
