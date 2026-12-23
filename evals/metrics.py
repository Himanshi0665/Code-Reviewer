"""Turn an eval results file (7.2) into numbers (7.3). Offline: no LLM calls, no network.

    python -m evals.metrics evals/results/groq-20261223T103706Z.json

Matching rule: a finding matches a labeled entry when the file is the same, the line is within +-3 (new-file side)
and the category is the same (severity and source do not matter). Matching is one-to-one and goes through the
findings in their saved order:
  - hit:            it matches a planted bug that no earlier finding matched (the nearest line if several);
  - acceptable:     it matches an `also_acceptable` entry: neutral, neither a hit nor a false positive; an
                    acceptable entry that nobody reports is not a miss;
  - duplicate:      it matches only a bug an earlier finding already hit: counted as a false positive (your
                    answer 3, the strict rule), and also counted on its own;
  - false positive: it matches nothing. Lint and other static findings too: only labeled `also_acceptable`
                    entries are neutral (your answer 1). Static false positives are listed on their own line.

Rules for the report:
  - held-out PRs are the headline; tuned PRs (used to tune the prompts) are reported separately, never combined;
  - every figure shows its counts: "7 of 10 (70%)";
  - an errored PR is "not reviewed (error)": its bugs count as missed in the headline recall, with "recall on
    reviewed PRs" next to it, and it adds no findings;
  - three stages show what each check changes: raw (static + LLM candidates), after the code checks, after the
    judge (the final findings);
  - requests = investigate rounds + 1 judge call when any LLM finding passed the code checks (cached or not);
    HTTP attempts = `llm_calls` (fresh calls only, including 429 retries).
The labels must be the ones the run used (same labels_sha256), so they cannot change after seeing results.
"""

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from evals.labels import (
    LABELS_PATH,
    EvalSet,
    Expected,
    LabeledPR,
    labels_sha256,
    load_labels,
)
from evals.prompt_freeze import FROZEN_SHA256
from evals.run_eval import error_kind
from reviewer.text import safe

LINE_TOLERANCE = 3
CATEGORIES = ("bug", "security", "error_handling", "missing_test")
STAGES = {"raw": "raw (static + LLM candidates)", "after_code_checks": "after the code checks",
          "after_judge": "after the judge (final)"}
SETS: dict[EvalSet, str] = {"held_out": "Held-out PRs (headline)", "tuned": "Tuned PRs (used to tune the prompts)"}
REASON_CHARS = 120
FORMAT_VERSION = 1

Outcome = Literal["hit", "acceptable", "duplicate", "false_positive"]
Finding = dict[str, Any]  # a finding as saved in the results file


class MetricsError(Exception):
    """The results file cannot be scored (one clear line)."""


# --- matching -----------------------------------------------------------------------------------------------------

def matches(finding: Finding, expected: Expected) -> bool:
    """Same file, line within +-3, same category."""
    return (finding["file"] == expected.file and abs(finding["line"] - expected.line) <= LINE_TOLERANCE
            and finding["category"] == expected.category)


@dataclass(frozen=True)
class Judged:
    finding: Finding
    outcome: Outcome
    label: Expected | None  # the bug or acceptable entry it matched (for a duplicate: the bug already hit)


@dataclass(frozen=True)
class PRMatch:
    label: LabeledPR
    judged: list[Judged]
    missed: list[Expected]

    def count(self, outcome: Outcome) -> int:
        return sum(j.outcome == outcome for j in self.judged)


def match_pr(findings: list[Finding], label: LabeledPR) -> PRMatch:
    """One-to-one matching of one PR's findings against its labels (rule at the top)."""
    open_bugs = list(label.bugs)
    judged = []
    for finding in findings:
        candidates = [bug for bug in open_bugs if matches(finding, bug)]
        if candidates:
            bug = min(candidates, key=lambda b: abs(b.line - finding["line"]))
            open_bugs.remove(bug)
            judged.append(Judged(finding, "hit", bug))
            continue
        acceptable = next((a for a in label.also_acceptable if matches(finding, a)), None)
        if acceptable:
            judged.append(Judged(finding, "acceptable", acceptable))
            continue
        already_hit = next((bug for bug in label.bugs if matches(finding, bug)), None)
        judged.append(Judged(finding, "duplicate" if already_hit else "false_positive", already_hit))
    return PRMatch(label, judged, open_bugs)


def near_miss(finding: Finding, label: LabeledPR) -> Expected | None:
    """A labeled entry in the same file within +-3 lines but with another category (information for 7.5)."""
    return next((e for e in [*label.bugs, *label.also_acceptable]
                 if e.file == finding["file"] and abs(e.line - finding["line"]) <= LINE_TOLERANCE
                 and e.category != finding["category"]), None)


# --- the results file -----------------------------------------------------------------------------------------

def _by_place(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: (f["file"], f["line"], f["source"]))  # validate's order


def judge_dropped(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in record["dropped_findings"] if d["stage"] == "llm_check"]


def stage_findings(record: dict[str, Any], stage: str) -> list[Finding]:
    """The findings a PR had at one stage."""
    if stage == "raw":
        return [*record["static_findings"], *record["candidate_findings"]]
    if stage == "after_code_checks":  # what the judge saw (the LLM findings) plus the static ones
        return _by_place([*record["final_findings"], *(d["finding"] for d in judge_dropped(record))])
    if stage == "after_judge":
        return list(record["final_findings"])
    raise ValueError(f"unknown stage {stage!r}")


def requests(record: dict[str, Any]) -> int:
    """LLM requests the review made (cached or fresh): one per investigate round, plus the judge call, which
    validate makes only when an LLM finding passed the code checks."""
    judged = sum(f["source"] == "llm" for f in record["final_findings"]) + len(judge_dropped(record))
    return record["rounds"] + (1 if judged else 0)


def is_reviewed(record: dict[str, Any]) -> bool:
    return record["status"] == "reviewed"


def kind(record: dict[str, Any]) -> str:
    """The error kind; files saved before error kinds existed are classified by the message, as --resume does."""
    return record.get("error_kind") or error_kind(record["error"] or "")


# --- scores ---------------------------------------------------------------------------------------------------

def ratio(part: int, whole: int) -> str:
    """'7 of 10 (70%)'; '0 of 0 (n/a)'."""
    return f"{part} of {whole} ({100 * part / whole:.0f}%)" if whole else f"{part} of {whole} (n/a)"


@dataclass
class Score:
    """One set at one stage. Recall counts by the bug's category, precision by the finding's."""
    bugs: Counter = field(default_factory=Counter)
    hits: Counter = field(default_factory=Counter)
    reviewed_bugs: Counter = field(default_factory=Counter)
    reviewed_hits: Counter = field(default_factory=Counter)
    false_positives: Counter = field(default_factory=Counter)  # duplicates included
    duplicates: int = 0
    acceptable: int = 0
    static_false_positives: list[tuple[int, Finding]] = field(default_factory=list)

    def add(self, match: PRMatch, reviewed: bool) -> None:
        for bug in match.label.bugs:
            self.bugs[bug.category] += 1
            if reviewed:
                self.reviewed_bugs[bug.category] += 1
        for judged in match.judged:
            category = judged.finding["category"]
            if judged.outcome == "hit":
                self.hits[category] += 1
                self.reviewed_hits[category] += 1  # only reviewed PRs have findings
            elif judged.outcome == "acceptable":
                self.acceptable += 1
            else:
                self.false_positives[category] += 1
                self.duplicates += judged.outcome == "duplicate"
                if judged.finding["source"] != "llm":
                    self.static_false_positives.append((match.label.pr, judged.finding))

    def recall(self, category: str | None = None) -> str:
        return ratio(_get(self.hits, category), _get(self.bugs, category))

    def reviewed_recall(self, category: str | None = None) -> str:
        return ratio(_get(self.reviewed_hits, category), _get(self.reviewed_bugs, category))

    def precision(self, category: str | None = None) -> str:
        hits = _get(self.hits, category)
        return ratio(hits, hits + _get(self.false_positives, category))


def _get(counter: Counter, category: str | None) -> int:
    return counter[category] if category else sum(counter.values())


def score(records: list[dict[str, Any]], labels: dict[int, LabeledPR], stage: str) -> Score:
    result = Score()
    for record in records:
        result.add(match_pr(stage_findings(record, stage), labels[record["pr"]]), is_reviewed(record))
    return result


# --- loading --------------------------------------------------------------------------------------------------

def load_results(path: Path, labels_path: Path = LABELS_PATH) -> tuple[dict[str, Any], dict[int, LabeledPR]]:
    """Read a results file and the labels it was made with. Refuses other labels or unknown PRs."""
    try:
        results = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MetricsError(f"Cannot read {path.name}: {type(exc).__name__}") from None
    if results.get("format") != FORMAT_VERSION:
        raise MetricsError(f"{path.name}: unknown results format {results.get('format')!r}")
    if results.get("labels_sha256") != labels_sha256(labels_path):
        raise MetricsError(f"{path.name} was made with other labels (labels_sha256 differs from "
                           f"{labels_path.name}); refusing to score it.")
    labels = {p.pr: p for p in load_labels(labels_path).prs}
    unknown = sorted({r["pr"] for r in results["prs"]} - labels.keys())
    if unknown:
        raise MetricsError(f"{path.name} has PRs that are not in {labels_path.name}: {unknown}")
    return results, labels


# --- the report (markdown) ------------------------------------------------------------------------------------

def _place(finding: Finding) -> str:
    rule = f" {finding['rule_id']}" if finding.get("rule_id") else ""
    return f"`{safe(finding['file'])}:{finding['line']}` {finding['category']} ({finding['source']}{rule})"


def _reason(text: str) -> str:
    text = safe(text.removeprefix("LLM check: "))
    return text if len(text) <= REASON_CHARS else text[:REASON_CHARS - 3] + "..."


def _prs(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers) if numbers else "none"


def judge_changes(records: list[dict[str, Any]], labels: dict[int, LabeledPR]) -> list[str]:
    """What the judge removed, judged against the labels at the stage it saw."""
    meaning = {"hit": "TRUE finding dropped (planted bug)", "false_positive": "false positive removed",
               "duplicate": "duplicate removed", "acceptable": "acceptable finding dropped"}
    lines = []
    for record in records:
        dropped = {id(d["finding"]): d["reason"] for d in judge_dropped(record)}
        for judged in match_pr(stage_findings(record, "after_code_checks"), labels[record["pr"]]).judged:
            if id(judged.finding) in dropped:
                lines.append(f"- PR #{record['pr']} {_place(judged.finding)}: {meaning[judged.outcome]}. "
                             f"Reason: {_reason(dropped[id(judged.finding)])}")
    return lines


def near_misses(records: list[dict[str, Any]], labels: dict[int, LabeledPR]) -> list[str]:
    lines = []
    for record in records:
        label = labels[record["pr"]]
        for judged in match_pr(stage_findings(record, "after_judge"), label).judged:
            entry = near_miss(judged.finding, label) if judged.outcome == "false_positive" else None
            if entry:
                lines.append(f"- PR #{record['pr']} {_place(judged.finding)}; labeled `{entry.file}:{entry.line}` "
                             f"is {entry.category}")
    return lines


def _average(records: list[dict[str, Any]], key: Any) -> str:
    return f"{sum(key(r) for r in records) / len(records):.1f}" if records else "n/a"


def cost_table(records: list[dict[str, Any]]) -> list[str]:
    reviewed = [r for r in records if is_reviewed(r)]
    fresh = [r for r in reviewed if r["cache_hits"] == 0]
    rows = ["| Reviewed PRs | Requests | HTTP attempts (fresh) | Cache hits | Tokens (fresh) | Seconds |", "|---|---|---|---|---|---|"]
    for name, group in [(f"all reviewed ({len(reviewed)})", reviewed), (f"fresh, no cache hits ({len(fresh)})", fresh)]:
        rows.append(f"| {name} | {_average(group, requests)} | {_average(group, lambda r: r['llm_calls'])} | "
                    f"{_average(group, lambda r: r['cache_hits'])} | {_average(group, lambda r: r['tokens'])} | "
                    f"{_average(group, lambda r: r['seconds'])} |")
    return rows


def pr_table(records: list[dict[str, Any]], labels: dict[int, LabeledPR]) -> list[str]:
    rows = ["| PR | Status | Bugs found | False positives | Requests | HTTP attempts (fresh) | Cache hits | Seconds |",
            "|---|---|---|---|---|---|---|---|"]
    for record in records:
        match = match_pr(stage_findings(record, "after_judge"), labels[record["pr"]])
        reviewed = is_reviewed(record)
        status = "reviewed" if reviewed else f"not reviewed (error: {kind(record)})"
        rows.append(f"| #{record['pr']} | {status} | {match.count('hit')} of {len(match.label.bugs)} | "
                    f"{match.count('false_positive') + match.count('duplicate')} | "
                    f"{requests(record) if reviewed else 'n/a'} | {record['llm_calls']} | {record['cache_hits']} | "
                    f"{record['seconds']} |")
    return rows


def set_report(eval_set: EvalSet, results: dict[str, Any], labels: dict[int, LabeledPR]) -> list[str]:
    records = [r for r in results["prs"] if labels[r["pr"]].set == eval_set]
    ran = {r["pr"] for r in records}
    not_run = sorted(p for p, label in labels.items() if label.set == eval_set and p not in ran)
    errored = [r for r in records if not is_reviewed(r)]
    out = [f"## {SETS[eval_set]}", ""]
    if not_run:
        out += [f"**Not run yet: {_prs(not_run)}.** Partial results: these PRs are left out of every number below.",
                ""]
    if errored:
        out += [(f"Not reviewed (error): {_prs([r['pr'] for r in errored])}. Their bugs count as missed in Recall; "
                f"Recall on reviewed PRs leaves them out."), ""]
    if not records:
        return [*out, "No PRs of this set in the results.", ""]

    scores = {stage: score(records, labels, stage) for stage in STAGES}
    out += ["| Stage | Recall | Recall on reviewed PRs | Precision | False positives | of which duplicates |",
            "|---|---|---|---|---|---|"]
    for stage, name in STAGES.items():
        s = scores[stage]
        out.append(f"| {name} | {s.recall()} | {s.reviewed_recall()} | {s.precision()} | "
                   f"{sum(s.false_positives.values())} | {s.duplicates} |")
    final = scores["after_judge"]
    static = "; ".join(f"PR #{pr} {_place(f)}" for pr, f in final.static_false_positives) or "none"
    out += ["", f"Static false positives (after the judge): {static}.",
            f"Acceptable findings (neutral, after the judge): {final.acceptable}.", ""]

    out += ["Per category, after the judge:", "", "| Category | Recall | Recall on reviewed PRs | Precision |",
            "|---|---|---|---|"]
    out += [f"| {c} | {final.recall(c)} | {final.reviewed_recall(c)} | {final.precision(c)} |" for c in CATEGORIES]

    clean = [r for r in records if not labels[r["pr"]].bugs and is_reviewed(r)]
    if clean:
        quiet = sum(not match_pr(stage_findings(r, "after_judge"), labels[r["pr"]]).count("false_positive")
                    for r in clean)
        out += ["", f"Clean PRs with no false positives (after the judge): {ratio(quiet, len(clean))}."]

    out += ["", "What the judge changed:", "", *(judge_changes(records, labels) or ["- nothing dropped"]),
            "", "Near misses (false positives at a labeled place, other category; for 7.5):", "",
            *(near_misses(records, labels) or ["- none"]),
            "", "Cost per PR (averages):", "", *cost_table(records), "", "Per PR (after the judge):", "",
            *pr_table(records, labels), ""]
    return out


def report(results: dict[str, Any], labels: dict[int, LabeledPR], name: str) -> str:
    frozen = "frozen" if results.get("prompt_fingerprint") == FROZEN_SHA256 else "NOT the frozen prompts"
    out = [f"# Eval metrics: {results['provider']} {results['model']}", "",
           (f"Results `{safe(name)}`, started {results['started_at']}, cache {'on' if results['cache'] else 'off'}, "
           f"prompts {frozen}, labels unchanged since the run."), ""]
    if results.get("stopped"):
        out += [f"**The run stopped and is incomplete:** {safe(results['stopped'])}", ""]
    changed = [r["pr"] for r in results["prs"] if r.get("head_sha_matches") is False]
    if changed:
        out += [f"**Head SHA changed since labeling:** {_prs(changed)}.", ""]
    errors = [r for r in results["prs"] if not is_reviewed(r)]
    for record in errors:
        out.append(f"- PR #{record['pr']} not reviewed ({kind(record)} error): "
                   f"{_reason(record['error'] or '')}")
    if errors:
        out.append("")
    for eval_set in SETS:
        out += set_report(eval_set, results, labels)
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.metrics", description=__doc__.splitlines()[0])
    parser.add_argument("results", type=Path, help="a results file from evals.run_eval")
    args = parser.parse_args(argv)
    try:
        results, labels = load_results(args.results)
    except MetricsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.reconfigure(errors="backslashreplace")  # a Windows console cannot show every character
    sys.stdout.write(report(results, labels, args.results.name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
