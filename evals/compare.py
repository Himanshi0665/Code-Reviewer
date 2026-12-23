"""Compare eval runs side by side, one column per model (7.4). Offline: no LLM calls, no network.

    python -m evals.compare evals/results/groq-20261223T103706Z.json evals/results/groq-20261223T130755Z.json

Every number comes from evals/metrics.py (the same matching rule and scores; nothing is computed twice). Held-out
PRs are the headline; tuned PRs are shown separately, never combined. Cost is averaged over reviewed held-out PRs
only (tuned PRs may come from the cache). The runs must use the frozen prompts and the current labels.

evals/RESULTS.md holds this output between the markers below; tests/test_results_md.py checks it is identical, so
no number in RESULTS.md can be edited by hand.
"""

import argparse
import statistics
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evals.labels import LABELS_PATH, EvalSet, LabeledPR
from evals.metrics import (
    CATEGORIES,
    MetricsError,
    is_reviewed,
    kind,
    load_results,
    match_pr,
    ratio,
    requests,
    score,
    stage_findings,
)
from evals.prompt_freeze import FROZEN_SHA256

START_MARKER = "<!-- evals.compare:"  # followed by the results files, then " -->"
END_MARKER = "<!-- end evals.compare -->"


@dataclass(frozen=True)
class Run:
    name: str  # the results file name
    results: dict[str, Any]

    @property
    def title(self) -> str:
        return f"{self.results['provider']} {self.results['model']}"

    def records(self, labels: dict[int, LabeledPR], eval_set: EvalSet) -> list[dict[str, Any]]:
        return [r for r in self.results["prs"] if labels[r["pr"]].set == eval_set]

    def not_run(self, labels: dict[int, LabeledPR]) -> list[int]:
        ran = {r["pr"] for r in self.results["prs"]}
        return sorted(p for p in labels if p not in ran)


def load_runs(paths: list[Path], labels_path: Path = LABELS_PATH) -> tuple[list[Run], dict[int, LabeledPR]]:
    """Load each results file (same labels, frozen prompts, one column per model)."""
    runs, labels = [], {}
    for path in paths:
        results, labels = load_results(path, labels_path)
        if results.get("prompt_fingerprint") != FROZEN_SHA256:
            raise MetricsError(f"{path.name} was not made with the frozen prompts; refusing to compare it.")
        runs.append(Run(path.name, results))
    titles = [run.title for run in runs]
    if len(set(titles)) != len(titles):
        raise MetricsError(f"The same model appears twice: {titles}")
    return runs, labels


# --- table helpers ------------------------------------------------------------------------------------------------

def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header),
            *("| " + " | ".join(row) + " |" for row in rows)]


def _prs(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers) if numbers else "none"


def _mean(values: list[float]) -> str:
    return f"{statistics.fmean(values):.1f}" if values else "n/a"


def _median(values: list[float]) -> str:
    return f"{statistics.median(values):.1f}" if values else "n/a"


def _status(run: Run, labels: dict[int, LabeledPR]) -> str:
    problems = []
    if run.results.get("stopped"):
        problems.append("stopped")
    if run.not_run(labels):
        problems.append(f"not run: {_prs(run.not_run(labels))}")
    return "complete" if not problems and run.results.get("finished_at") else "INCOMPLETE (" + (
        "; ".join(problems) or "not finished") + ")"


def _errored(records: list[dict[str, Any]]) -> str:
    errored = [r["pr"] for r in records if not is_reviewed(r)]
    return ratio(len(errored), len(records)) + (f": {_prs(errored)}" if errored else "")


# --- sections -----------------------------------------------------------------------------------------------------

def status_table(runs: list[Run], labels: dict[int, LabeledPR]) -> list[str]:
    rows = [
        ["Results file", *(f"`{run.name}`" for run in runs)],
        ["Run", *(_status(run, labels) for run in runs)],
        ["PRs run", *(str(len(run.results["prs"])) for run in runs)],
        ["Head SHA changed since labeling",
         *(_prs([r["pr"] for r in run.results["prs"] if r.get("head_sha_matches") is False]) for run in runs)],
    ]
    return _table(["", *(run.title for run in runs)], rows)


def scores_table(runs: list[Run], labels: dict[int, LabeledPR], eval_set: EvalSet) -> list[str]:
    def row(name: str, value: Callable[[Run, list[dict[str, Any]]], str]) -> list[str]:
        return [name, *(value(run, run.records(labels, eval_set)) for run in runs)]

    def at(stage: str, method: str) -> Callable[[Run, list[dict[str, Any]]], str]:
        return lambda run, records: getattr(score(records, labels, stage), method)()

    def false_positives(run: Run, records: list[dict[str, Any]]) -> str:
        final = score(records, labels, "after_judge")
        return (f"{sum(final.false_positives.values())} ({len(final.static_false_positives)} static, "
                f"{final.duplicates} duplicates)")

    def clean(run: Run, records: list[dict[str, Any]]) -> str:
        reviewed = [r for r in records if not labels[r["pr"]].bugs and is_reviewed(r)]
        quiet = sum(not match_pr(stage_findings(r, "after_judge"), labels[r["pr"]]).count("false_positive")
                    for r in reviewed)
        return ratio(quiet, len(reviewed))

    rows = [
        row("Recall, before the judge", at("after_code_checks", "recall")),
        row("Recall, after the judge", at("after_judge", "recall")),
        row("Recall on reviewed PRs, after the judge", at("after_judge", "reviewed_recall")),
        row("Precision, before the judge", at("after_code_checks", "precision")),
        row("Precision, after the judge", at("after_judge", "precision")),
        row("False positives, after the judge", false_positives),
        row("Clean PRs with no false positives", clean),
        row("Not reviewed (error)", lambda run, records: _errored(records)),
    ]
    return _table(["Metric", *(run.title for run in runs)], rows)


def category_table(runs: list[Run], labels: dict[int, LabeledPR]) -> list[str]:
    finals = [score(run.records(labels, "held_out"), labels, "after_judge") for run in runs]
    header = ["Category", *(f"Recall, {run.title}" for run in runs), *(f"Precision, {run.title}" for run in runs)]
    rows = [[c, *(s.recall(c) for s in finals), *(s.precision(c) for s in finals)] for c in CATEGORIES]
    return _table(header, rows)


def cost_table(runs: list[Run], labels: dict[int, LabeledPR]) -> list[str]:
    reviewed = [[r for r in run.records(labels, "held_out") if is_reviewed(r)] for run in runs]
    rows = [
        ["Reviewed held-out PRs counted", *(str(len(group)) for group in reviewed)],
        ["Requests (mean)", *(_mean([requests(r) for r in group]) for group in reviewed)],
        ["HTTP attempts, with 429 retries (mean)", *(_mean([r["llm_calls"] for r in group]) for group in reviewed)],
        ["Tokens (mean)", *(_mean([r["tokens"] for r in group]) for group in reviewed)],
        ["Seconds (mean)", *(_mean([r["seconds"] for r in group]) for group in reviewed)],
        ["Seconds (median)", *(_median([r["seconds"] for r in group]) for group in reviewed)],
    ]
    return _table(["Per reviewed held-out PR", *(run.title for run in runs)], rows)


def _outcome(record: dict[str, Any] | None, label: LabeledPR) -> str:
    if record is None:
        return "not run"
    if not is_reviewed(record):
        return f"not reviewed ({kind(record)} error)"
    match = match_pr(stage_findings(record, "after_judge"), label)
    found = f"{match.count('hit')} of {len(label.bugs)} found" if label.bugs else "clean"
    return f"{found}, {match.count('false_positive') + match.count('duplicate')} FP"


def pr_table(runs: list[Run], labels: dict[int, LabeledPR]) -> list[str]:
    by_run = [{r["pr"]: r for r in run.results["prs"]} for run in runs]
    rows = [[f"#{pr}", label.set, *(_outcome(records.get(pr), label) for records in by_run)]
            for pr, label in sorted(labels.items())]
    return _table(["PR", "Set", *(run.title for run in runs)], rows)


def compare(runs: list[Run], labels: dict[int, LabeledPR]) -> str:
    out = ["### Runs", "", *status_table(runs, labels), ""]
    incomplete = [run.title for run in runs if _status(run, labels) != "complete"]
    if incomplete:
        out += [f"**Incomplete run(s): {', '.join(incomplete)}. Their numbers cover only the PRs run.**", ""]
    out += ["### Held-out PRs (headline)", "", *scores_table(runs, labels, "held_out"), "",
            "### Held-out PRs per category, after the judge", "", *category_table(runs, labels), "",
            "### Cost", "", *cost_table(runs, labels), "",
            "### Tuned PRs (the prompts were tuned on these, with gpt-oss-120b)", "",
            *scores_table(runs, labels, "tuned"), "",
            "### Per PR, after the judge", "", *pr_table(runs, labels)]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.compare", description=__doc__.splitlines()[0])
    parser.add_argument("results", type=Path, nargs="+", help="results files from evals.run_eval, one per model")
    args = parser.parse_args(argv)
    try:
        runs, labels = load_runs(args.results)
    except MetricsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stdout.write(compare(runs, labels))
    return 0


if __name__ == "__main__":
    sys.exit(main())
