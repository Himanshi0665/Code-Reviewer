"""Tests for evals/metrics.py (7.3): the matching rule, the scores and the report. Offline, no LLM."""

import json

import pytest
import yaml

from evals import metrics
from evals.labels import Expected, LabeledPR, labels_sha256
from evals.prompt_freeze import FROZEN_SHA256


def expected(file="shop/a.py", line=50, category="bug", severity="medium"):
    return Expected(file=file, line=line, category=category, severity=severity, description="d",
                    expected_source="llm")


def label(pr=4, bugs=(), acceptable=(), eval_set="held_out"):
    return LabeledPR(pr=pr, set=eval_set, branch=f"b{pr}", title=f"PR {pr}", head_sha="abc1234", ci="success",
                     bugs=list(bugs), also_acceptable=list(acceptable))


def finding(file="shop/a.py", line=50, category="bug", source="llm", severity="medium", rule_id=None):
    return {"file": file, "line": line, "category": category, "severity": severity, "message": "m",
            "evidence": "e", "source": source, "rule_id": rule_id}


def record(pr=4, status="reviewed", static=(), candidates=(), final=(), dropped=(), rounds=2, error=None,
           llm_calls=3, cache_hits=0, tokens=100, seconds=5.0, **extra):
    return {"pr": pr, "status": status, "error": error, "static_findings": list(static),
            "candidate_findings": list(candidates), "final_findings": list(final), "dropped_findings": list(dropped),
            "rounds": rounds, "no_report_after_last_round": False, "llm_calls": llm_calls, "cache_hits": cache_hits,
            "tokens": tokens, "seconds": seconds, "head_sha_matches": True, **extra}


def judge_drop(f, reason="LLM check: speculative"):
    return {"finding": f, "reason": reason, "stage": "llm_check"}


def code_drop(f, reason="duplicate of bandit B608 at shop/a.py:50"):
    return {"finding": f, "reason": reason, "stage": "code_check"}


# --- the matching rule ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("line, hit", [(47, True), (46, False), (53, True), (54, False), (50, True)])
def test_the_line_may_differ_by_at_most_3(line, hit):
    assert metrics.matches(finding(line=line), expected(line=50)) is hit


def test_the_file_and_category_must_be_the_same_but_not_severity_or_source():
    bug = expected()
    assert not metrics.matches(finding(file="shop/b.py"), bug)
    assert not metrics.matches(finding(category="security"), bug)
    assert metrics.matches(finding(severity="low", source="bandit", rule_id="B608"), bug)


def test_one_to_one_the_first_match_is_a_hit_and_an_extra_one_a_duplicate():
    result = metrics.match_pr([finding(line=51), finding(line=49), finding(file="shop/z.py")],
                              label(bugs=[expected()]))

    assert [j.outcome for j in result.judged] == ["hit", "duplicate", "false_positive"]
    assert result.missed == []


def test_a_finding_takes_the_nearest_open_bug():
    near, far = expected(line=52), expected(line=48)
    result = metrics.match_pr([finding(line=51), finding(line=47)], label(bugs=[far, near]))

    assert [(j.outcome, j.label.line) for j in result.judged] == [("hit", 52), ("hit", 48)]


def test_acceptable_entries_are_neutral_and_unreported_ones_are_not_misses():
    pickle_import = expected(line=5, category="security", severity="low")
    unused = expected(file="shop/b.py", line=9)
    result = metrics.match_pr([finding(line=5, category="security", source="bandit", rule_id="B403")],
                              label(bugs=[expected(line=52, category="security")], acceptable=[pickle_import, unused]))

    assert [j.outcome for j in result.judged] == ["acceptable"]
    assert [b.line for b in result.missed] == [52]  # the bug is missed; the unreported acceptable entry is not


def test_a_finding_matching_an_acceptable_entry_is_neutral_even_after_the_bug_was_hit():
    result = metrics.match_pr([finding(line=50), finding(line=48)],
                              label(bugs=[expected(line=50)], acceptable=[expected(line=47)]))

    assert [j.outcome for j in result.judged] == ["hit", "acceptable"]


def test_near_miss_is_the_right_place_with_another_category():
    lab = label(bugs=[expected(line=50, category="bug")])

    assert metrics.near_miss(finding(line=52, category="error_handling"), lab).line == 50
    assert metrics.near_miss(finding(line=55, category="error_handling"), lab) is None
    assert metrics.near_miss(finding(line=50, category="bug"), lab) is None


# --- stages, requests, scores -----------------------------------------------------------------------------------

def test_the_three_stages():
    static, repeat, kept, weak = (finding(source="bandit", rule_id="B608", category="security"),
                                  finding(category="security"), finding(line=9), finding(line=7))
    rec = record(static=[static], candidates=[kept, repeat, weak], final=[static, kept],
                 dropped=[code_drop(repeat), judge_drop(weak)])

    assert metrics.stage_findings(rec, "raw") == [static, kept, repeat, weak]
    assert metrics.stage_findings(rec, "after_code_checks") == [weak, kept, static]  # by file, line, source
    assert metrics.stage_findings(rec, "after_judge") == [static, kept]


@pytest.mark.parametrize("rec, expected_requests", [
    (record(rounds=3, final=[finding()]), 4),  # an LLM finding was judged
    (record(rounds=3, dropped=[judge_drop(finding())]), 4),  # the judge dropped it
    (record(rounds=1, final=[finding(source="bandit")], dropped=[code_drop(finding())]), 1),  # judge not called
    (record(rounds=8), 8),  # no findings at all
])
def test_requests_are_rounds_plus_the_judge_call_when_it_ran(rec, expected_requests):
    assert metrics.requests(rec) == expected_requests


@pytest.mark.parametrize("part, whole, text", [(7, 10, "7 of 10 (70%)"), (2, 3, "2 of 3 (67%)"),
                                               (0, 0, "0 of 0 (n/a)"), (0, 4, "0 of 4 (0%)")])
def test_ratio_shows_the_counts(part, whole, text):
    assert metrics.ratio(part, whole) == text


def test_scores_count_duplicates_and_static_findings_as_false_positives():
    labels = {4: label(4, bugs=[expected(category="security")])}
    rec = record(4, final=[finding(category="security", source="bandit", rule_id="B608"),
                           finding(line=52, category="security"),
                           finding(file="shop/b.py", line=3, category="bug", source="ruff", rule_id="F401")])

    s = metrics.score([rec], labels, "after_judge")

    assert s.recall() == "1 of 1 (100%)" and s.precision() == "1 of 3 (33%)" and s.duplicates == 1
    assert [(pr, f["rule_id"]) for pr, f in s.static_false_positives] == [(4, "F401")]


def test_recall_by_the_bugs_category_and_precision_by_the_findings():
    labels = {4: label(4, bugs=[expected(), expected(file="shop/b.py", category="missing_test")])}
    rec = record(4, final=[finding(), finding(file="shop/c.py", category="missing_test")])

    s = metrics.score([rec], labels, "after_judge")

    assert (s.recall("bug"), s.precision("bug")) == ("1 of 1 (100%)", "1 of 1 (100%)")
    assert (s.recall("missing_test"), s.precision("missing_test")) == ("0 of 1 (0%)", "0 of 1 (0%)")
    assert (s.recall("security"), s.precision("security")) == ("0 of 0 (n/a)", "0 of 0 (n/a)")


def test_an_errored_prs_bugs_are_missed_in_recall_but_not_in_recall_on_reviewed_prs():
    labels = {4: label(4, bugs=[expected()]), 5: label(5, bugs=[expected()])}
    records = [record(4, status="error", error="LLMError: x (HTTP 400)"), record(5, final=[finding()])]

    s = metrics.score(records, labels, "after_judge")

    assert s.recall() == "1 of 2 (50%)" and s.reviewed_recall() == "1 of 1 (100%)"
    assert s.precision() == "1 of 1 (100%)"


def test_judge_changes_name_the_true_finding_it_dropped():
    true, wrong = finding(line=50), finding(file="shop/b.py", line=3, category="missing_test")
    labels = {6: label(6, bugs=[expected()])}
    rec = record(6, candidates=[true, wrong], dropped=[judge_drop(true, "LLM check: relies on unseen code"),
                                                       judge_drop(wrong, "LLM check: has_tests is true")])

    lines = metrics.judge_changes([rec], labels)

    assert lines == [("- PR #6 `shop/a.py:50` bug (llm): TRUE finding dropped (planted bug). Reason: relies on unseen "
                     "code"),
                     "- PR #6 `shop/b.py:3` missing_test (llm): false positive removed. Reason: has_tests is true"]


def test_judge_reasons_are_made_safe_and_short():
    text = metrics._reason("LLM check: \x1b[31m" + "x" * 300)

    assert "\x1b" not in text and text.startswith("\\x1b[31m") and len(text) == metrics.REASON_CHARS


# --- loading and the report -------------------------------------------------------------------------------------

@pytest.fixture
def files(tmp_path):
    """A labels file (PRs 1 tuned, 4 and 5 held-out bugs, 14 clean) and a matching results file."""
    labels_data = {"repo": "o/r", "base": "main", "prs": [
        label(1, bugs=[expected(category="security")], eval_set="tuned").model_dump(),
        label(4, bugs=[expected()]).model_dump(),
        label(5, bugs=[expected(file="shop/b.py")]).model_dump(),
        label(14).model_dump(),
    ]}
    labels_path = tmp_path / "labels.yaml"
    labels_path.write_text(yaml.safe_dump(labels_data), encoding="utf-8")
    results = {"format": 1, "provider": "groq", "model": "m", "started_at": "2026-12-24T09:00:00Z", "cache": True,
               "prompt_fingerprint": FROZEN_SHA256, "labels_sha256": labels_sha256(labels_path), "stopped": None,
               "prs": [record(1, final=[finding(category="security", source="bandit", rule_id="B608")],
                              cache_hits=1, llm_calls=0, rounds=1),
                       record(4, status="error", error="LLMError: groq refused the request (HTTP 400): bad call"),
                       record(5, final=[finding(file="shop/b.py")], candidates=[finding(file="shop/b.py")]),
                       record(14, final=[finding(file="shop/c.py", line=2)])]}
    results_path = tmp_path / "run.json"
    results_path.write_text(json.dumps(results), encoding="utf-8")
    return labels_path, results_path, results


def test_load_results_reads_a_matching_file(files):
    labels_path, results_path, _ = files

    results, labels = metrics.load_results(results_path, labels_path)

    assert sorted(labels) == [1, 4, 5, 14] and len(results["prs"]) == 4


@pytest.mark.parametrize("change, message", [
    ({"labels_sha256": "0" * 64}, "made with other labels"),
    ({"format": 2}, "unknown results format"),
])
def test_load_results_refuses_other_labels_or_formats(files, change, message):
    labels_path, results_path, results = files
    results_path.write_text(json.dumps({**results, **change}), encoding="utf-8")

    with pytest.raises(metrics.MetricsError, match=message):
        metrics.load_results(results_path, labels_path)


def test_load_results_refuses_prs_that_are_not_labeled(files):
    labels_path, results_path, results = files
    results["prs"].append(record(99))
    results_path.write_text(json.dumps(results), encoding="utf-8")

    with pytest.raises(metrics.MetricsError, match=r"not in labels.yaml: \[99\]"):
        metrics.load_results(results_path, labels_path)


def test_load_results_refuses_a_file_that_is_not_json(files):
    labels_path, results_path, _ = files
    results_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(metrics.MetricsError, match="Cannot read run.json"):
        metrics.load_results(results_path, labels_path)


def test_the_report_puts_held_out_first_and_never_combines_the_sets(files):
    labels_path, results_path, _ = files
    text = metrics.report(*metrics.load_results(results_path, labels_path), "run.json")

    headings = [line for line in text.splitlines() if line.startswith("## ")]
    assert headings == ["## Held-out PRs (headline)", "## Tuned PRs (used to tune the prompts)"]
    held_out = text.split("## Tuned")[0]
    assert "| after the judge (final) | 1 of 2 (50%) | 1 of 1 (100%) | 1 of 2 (50%) | 1 | 0 |" in held_out
    assert "Clean PRs with no false positives (after the judge): 0 of 1 (0%)." in held_out
    assert "PR #4 not reviewed (reviewer error)" in text  # classified by its message
    assert "| #4 | not reviewed (error: reviewer) | 0 of 1 |" in held_out
    assert "prompts frozen" in text and "Not run yet" not in text


def test_the_report_flags_partial_runs_changed_heads_and_unfrozen_prompts(files):
    labels_path, results_path, results = files
    results["prs"] = [r for r in results["prs"] if r["pr"] != 14]
    results["prs"][0]["head_sha_matches"] = False
    results["prompt_fingerprint"] = "0" * 64
    results["stopped"] = "after PR #5: LLMError: rate limit (HTTP 429)"
    results_path.write_text(json.dumps(results), encoding="utf-8")

    text = metrics.report(*metrics.load_results(results_path, labels_path), "run.json")

    assert "**Not run yet: #14.**" in text and "**Head SHA changed since labeling:** #1." in text
    assert "NOT the frozen prompts" in text and "**The run stopped and is incomplete:**" in text


def test_main_prints_the_report_or_one_error_line(files, monkeypatch, capsys):
    labels_path, results_path, results = files
    real_load = metrics.load_results
    monkeypatch.setattr(metrics, "load_results", lambda path: real_load(path, labels_path))

    assert metrics.main([str(results_path)]) == 0
    assert capsys.readouterr().out.startswith("# Eval metrics: groq m")

    results_path.write_text(json.dumps({**results, "labels_sha256": "0" * 64}), encoding="utf-8")
    assert metrics.main([str(results_path)]) == 1
    assert capsys.readouterr().err.startswith("Error: run.json was made with other labels")
