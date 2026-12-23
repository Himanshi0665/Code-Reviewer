"""Tests for evals/compare.py (7.4): side-by-side tables from evals/metrics.py's scores. Offline, no LLM."""

import json

import pytest
import yaml

from evals import compare
from evals.labels import Expected, LabeledPR, labels_sha256
from evals.metrics import MetricsError
from evals.prompt_freeze import FROZEN_SHA256


def expected(file="shop/a.py", line=50, category="bug"):
    return Expected(file=file, line=line, category=category, severity="medium", description="d",
                    expected_source="llm")


def label(pr, bugs=(), eval_set="held_out"):
    return LabeledPR(pr=pr, set=eval_set, branch=f"b{pr}", title=f"PR {pr}", head_sha="abc1234", ci="success",
                     bugs=list(bugs), also_acceptable=[])


def finding(file="shop/a.py", line=50, category="bug", source="llm", rule_id=None):
    return {"file": file, "line": line, "category": category, "severity": "medium", "message": "m",
            "evidence": "e", "source": source, "rule_id": rule_id}


def record(pr, status="reviewed", final=(), dropped=(), rounds=2, error=None, llm_calls=3, cache_hits=0,
           tokens=1000, seconds=5.0):
    return {"pr": pr, "status": status, "error": error, "static_findings": [], "candidate_findings": list(final),
            "final_findings": list(final), "dropped_findings": list(dropped), "rounds": rounds,
            "no_report_after_last_round": False, "llm_calls": llm_calls, "cache_hits": cache_hits,
            "tokens": tokens, "seconds": seconds, "head_sha_matches": True}


@pytest.fixture
def world(tmp_path):
    """Labels: PR 1 tuned, PRs 4 and 5 held-out bugs, PR 14 clean. Two runs: a big and a small model."""
    labels_path = tmp_path / "labels.yaml"
    labels_path.write_text(yaml.safe_dump({"repo": "o/r", "base": "main", "prs": [
        label(1, [expected(category="security")], "tuned").model_dump(),
        label(4, [expected()]).model_dump(),
        label(5, [expected(file="shop/b.py", category="error_handling")]).model_dump(),
        label(14).model_dump()]}), encoding="utf-8")

    def write(name, model, prs, **header):
        results = {"format": 1, "provider": "groq", "model": model, "started_at": "2026-12-23T13:00:00Z",
                   "finished_at": "2026-12-23T13:30:00Z", "cache": True, "prompt_fingerprint": FROZEN_SHA256,
                   "labels_sha256": labels_sha256(labels_path), "stopped": None, "prs": prs, **header}
        path = tmp_path / name
        path.write_text(json.dumps(results), encoding="utf-8")
        return path

    big = write("big.json", "big", [
        record(1, final=[finding(category="security", source="bandit", rule_id="B608")], llm_calls=0, cache_hits=1,
               tokens=0, seconds=1.0),
        record(4, final=[finding(), finding(line=52)], tokens=2000, seconds=10.0),  # a hit and a duplicate
        record(5, final=[finding(file="shop/b.py", category="error_handling")], rounds=3, tokens=4000, seconds=30.0),
        record(14, final=[], rounds=1, tokens=500, seconds=2.0)])
    small = write("small.json", "small", [
        record(1, status="error", error="LLMError: groq refused the request (HTTP 400): bad call"),
        record(4, final=[], dropped=[{"finding": finding(), "reason": "LLM check: unsure", "stage": "llm_check"}]),
        record(5, final=[finding(file="shop/b.py", category="error_handling")]),
        record(14, final=[finding(file="shop/c.py", line=2, source="ruff", rule_id="F401")])])

    def load(*paths):
        return compare.load_runs(list(paths), labels_path)

    return labels_path, big, small, load


def rows(text, section):
    """The table rows of one ### section, as lists of cells."""
    body = text.split(f"### {section}\n")[1].split("\n### ")[0]
    lines = [line for line in body.splitlines() if line.startswith("|")][2:]  # skip the header and the separator
    return [[c.strip() for c in line.strip("|").split("|")] for line in lines]


def test_columns_follow_the_argument_order_and_held_out_comes_before_tuned(world):
    _, big, small, load = world
    text = compare.compare(*load(small, big))

    assert "| Metric | groq small | groq big |" in text
    sections = [line for line in text.splitlines() if line.startswith("### ")]
    assert sections == ["### Runs", "### Held-out PRs (headline)", "### Held-out PRs per category, after the judge",
                        "### Cost", "### Tuned PRs (the prompts were tuned on these, with gpt-oss-120b)",
                        "### Per PR, after the judge"]


def test_held_out_scores_come_from_metrics_before_and_after_the_judge(world):
    _, big, small, load = world
    table = {row[0]: row[1:] for row in rows(compare.compare(*load(big, small)), "Held-out PRs (headline)")}

    assert table["Recall, before the judge"] == ["2 of 2 (100%)", "2 of 2 (100%)"]
    assert table["Recall, after the judge"] == ["2 of 2 (100%)", "1 of 2 (50%)"]
    assert table["Precision, after the judge"] == ["2 of 3 (67%)", "1 of 2 (50%)"]  # big: a duplicate; small: F401
    assert table["False positives, after the judge"] == ["1 (0 static, 1 duplicates)", "1 (1 static, 0 duplicates)"]
    assert table["Clean PRs with no false positives"] == ["1 of 1 (100%)", "0 of 1 (0%)"]
    assert table["Not reviewed (error)"] == ["0 of 3 (0%)", "0 of 3 (0%)"]


def test_tuned_prs_are_scored_separately_and_errors_are_named(world):
    _, big, small, load = world
    table = {row[0]: row[1:] for row in rows(compare.compare(*load(big, small)),
                                             "Tuned PRs (the prompts were tuned on these, with gpt-oss-120b)")}

    assert table["Recall, after the judge"] == ["1 of 1 (100%)", "0 of 1 (0%)"]
    assert table["Recall on reviewed PRs, after the judge"] == ["1 of 1 (100%)", "0 of 0 (n/a)"]
    assert table["Not reviewed (error)"] == ["0 of 1 (0%)", "1 of 1 (100%): #1"]


def test_cost_counts_reviewed_held_out_prs_only(world):
    _, big, _small, load = world
    table = {row[0]: row[1:] for row in rows(compare.compare(*load(big)), "Cost")}

    assert table["Reviewed held-out PRs counted"] == ["3"]  # the cached tuned PR 1 is left out
    assert table["Requests (mean)"] == ["2.7"]  # (2+1 judge) + (3+1 judge) + 1
    assert table["Tokens (mean)"] == ["2166.7"] and table["Seconds (mean)"] == ["14.0"]
    assert table["Seconds (median)"] == ["10.0"]


def test_category_table(world):
    _, big, small, load = world
    table = {row[0]: row[1:] for row in rows(compare.compare(*load(big, small)),
                                             "Held-out PRs per category, after the judge")}

    assert table["bug"] == ["1 of 1 (100%)", "0 of 1 (0%)", "1 of 2 (50%)", "0 of 1 (0%)"]
    assert table["error_handling"] == ["1 of 1 (100%)", "1 of 1 (100%)", "1 of 1 (100%)", "1 of 1 (100%)"]


def test_per_pr_outcomes(world):
    _, big, small, load = world
    table = {row[0]: row[2:] for row in rows(compare.compare(*load(big, small)), "Per PR, after the judge")}

    assert table["#1"] == ["1 of 1 found, 0 FP", "not reviewed (reviewer error)"]
    assert table["#4"] == ["1 of 1 found, 1 FP", "0 of 1 found, 0 FP"]
    assert table["#14"] == ["clean, 0 FP", "clean, 1 FP"]


def test_an_incomplete_run_is_flagged_and_unrun_prs_shown(world, tmp_path):
    _labels_path, big, small, load = world
    results = json.loads(small.read_text(encoding="utf-8"))
    results["prs"] = results["prs"][:2]
    results.update(stopped="after PR #4: LLMError: groq rate limit reached (HTTP 429)", finished_at=None)
    small.write_text(json.dumps(results), encoding="utf-8")

    text = compare.compare(*load(big, small))

    assert "| Run | complete | INCOMPLETE (stopped; not run: #5, #14) |" in text
    assert "**Incomplete run(s): groq small. Their numbers cover only the PRs run.**" in text
    assert "| #5 | held_out | 1 of 1 found, 0 FP | not run |" in text


def test_load_runs_refuses_unfrozen_prompts_the_same_model_twice_and_other_labels(world):
    _labels_path, big, small, load = world
    with pytest.raises(MetricsError, match="same model appears twice"):
        load(big, big)

    results = json.loads(small.read_text(encoding="utf-8"))
    small.write_text(json.dumps({**results, "prompt_fingerprint": "0" * 64}), encoding="utf-8")
    with pytest.raises(MetricsError, match="small.json was not made with the frozen prompts"):
        load(big, small)

    small.write_text(json.dumps({**results, "labels_sha256": "0" * 64}), encoding="utf-8")
    with pytest.raises(MetricsError, match="made with other labels"):
        load(big, small)


def test_main_prints_the_tables_or_one_error_line(world, monkeypatch, capsys):
    labels_path, big, small, _load = world
    real = compare.load_runs
    monkeypatch.setattr(compare, "load_runs", lambda paths: real(paths, labels_path))

    assert compare.main([str(big), str(small)]) == 0
    assert capsys.readouterr().out.startswith("### Runs\n")
    assert compare.main([str(big), str(big)]) == 1
    assert capsys.readouterr().err.startswith("Error: The same model appears twice")
