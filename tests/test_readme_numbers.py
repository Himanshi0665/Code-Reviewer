"""README.md must not overclaim (8.2): every count it gives as "N of M", with its percentage if any, must appear in
evals/RESULTS.md exactly. Whitespace and bold markers are ignored, so a line break inside a figure is fine."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIGURE = re.compile(r"\b\d+ of \d+(?: \((?:\d+%|n/a)\))?")


def normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", ""))


def figures(text: str) -> list[str]:
    return FIGURE.findall(normalized(text))


def test_every_readme_figure_is_in_results_md():
    readme = figures((ROOT / "README.md").read_text(encoding="utf-8"))
    results = normalized((ROOT / "evals" / "RESULTS.md").read_text(encoding="utf-8"))

    assert readme, "the README gives no figures"
    missing = [figure for figure in readme if figure not in results]
    assert not missing, f"README figures not in RESULTS.md: {missing}"


def test_figures_keep_the_percentage_across_a_line_break():
    assert figures("found **7 of\n10 (70%)** and 3 of 4") == ["7 of 10 (70%)", "3 of 4"]
