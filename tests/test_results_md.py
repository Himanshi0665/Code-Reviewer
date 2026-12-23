"""evals/RESULTS.md: its tables must be exactly what evals.compare prints for the committed results files (7.4),
so no number can be edited by hand. The block starts with "<!-- evals.compare: <files> -->" and ends with
"<!-- end evals.compare -->"; the files are paths relative to the repository root."""

from pathlib import Path

from evals import compare

ROOT = Path(__file__).resolve().parent.parent
RESULTS_MD = ROOT / "evals" / "RESULTS.md"


def generated_block(text: str) -> tuple[list[str], str]:
    """The results files named in the start marker, and the text between the markers."""
    assert text.count(compare.START_MARKER) == 1 and text.count(compare.END_MARKER) == 1
    start = text.index(compare.START_MARKER)
    marker_end = text.index("-->", start)
    files = text[start + len(compare.START_MARKER):marker_end].split()
    body = text[marker_end + len("-->"):text.index(compare.END_MARKER)]
    return files, body.strip("\n") + "\n"


def test_results_md_tables_match_evals_compare():
    files, body = generated_block(RESULTS_MD.read_text(encoding="utf-8"))

    assert len(files) >= 2, "compare at least two runs"
    paths = [ROOT / name for name in files]
    assert all(p.is_file() and p.parent == ROOT / "evals" / "results" for p in paths), files
    assert body == compare.compare(*compare.load_runs(paths)), (
        "evals/RESULTS.md differs from evals.compare; re-run: python -m evals.compare " + " ".join(files))


def test_generated_block_reads_the_files_and_the_body():
    text = "intro\n<!-- evals.compare: a.json b.json -->\n### Runs\n\n| x |\n<!-- end evals.compare -->\noutro\n"

    assert generated_block(text) == (["a.json", "b.json"], "### Runs\n\n| x |\n")
