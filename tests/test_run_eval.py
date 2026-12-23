"""7.2: the eval runner and the labels loader. Offline: fake servers, fake nodes before approval, fake LLM counters."""

import json
import logging
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from evals import run_eval
from evals.labels import LabeledPR, Labels, load_labels
from reviewer import graph as graph_module
from reviewer.config import load_settings
from reviewer.llm import LLMError
from reviewer.state import DroppedFinding, Finding, PRInfo

STATIC = Finding(file="shop/a.py", line=5, category="security", severity="high", message="s", evidence="x = 1",
                 source="bandit", rule_id="B608")
KEPT = Finding(file="shop/a.py", line=9, category="bug", severity="medium", message="k", evidence="y = 2",
               source="llm")
DUPLICATE = KEPT.model_copy(update={"line": 5, "category": "security"})
WEAK = KEPT.model_copy(update={"line": 7, "message": "weak"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


def label(pr, sha="abc1234", eval_set="held_out"):
    return LabeledPR(pr=pr, set=eval_set, branch=f"b{pr}", title=f"PR {pr}", head_sha=sha, ci="success", bugs=[],
                     also_acceptable=[])


class FakeLLM:
    provider = SimpleNamespace(name="groq")
    model = "openai/gpt-oss-120b"

    def __init__(self):
        self.calls = self.cache_hits = self.tokens = 0


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Fake servers and nodes before approval; the real graph, approval interrupt and runner. Per PR behaviour:
    PR 1: findings, 2 rounds, a code-check drop and a judge drop; PR 2: no findings, last round without report;
    PR 3: head SHA changed since labeling; PR 4: raises a normal error; PR 5: Groq rate limit."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    log = logging.getLogger(run_eval.INVESTIGATE_LOGGER)
    w = SimpleNamespace(published=0, servers_opened=0, llm=FakeLLM(), path=tmp_path / "results" / "run.json")

    async def fetch_pr(state, github):
        number = state["pr"].number
        if number == 4:
            raise RuntimeError("checkout exploded")
        if number == 5:
            raise LLMError("groq rate limit reached (HTTP 429) after 2 retries; try again later")
        sha = ("fff0000" if number == 3 else "abc1234") + "0" * 33
        info = PRInfo(title="t", author="u", head_sha=sha, base_ref="main", url="https://github.com/o/r/pull/1",
                      ci_status="success")
        return {"pr_info": info, "changed_files": ["shop/a.py"], "changed_lines": {"shop/a.py": [5, 7, 9]}}

    def checkout(state, workspace_dir):
        return {"repo_dir": "r"}

    async def static_scan(state, analysis):
        return {"static_findings": [STATIC] if state["pr"].number == 1 else []}

    async def investigate(state, analysis, llm, max_rounds):
        if state["pr"].number == 2:
            for n in range(1, max_rounds + 1):
                log.info("investigate round %d: %d tokens, tools %s", n, 100, ["read_code"])
            log.warning("investigate: no report_findings after %d rounds; no candidate findings", max_rounds)
            llm.calls, llm.tokens = llm.calls + max_rounds, llm.tokens + 100 * max_rounds
            return {"candidate_findings": []}
        log.info("investigate round %d: %d tokens, tools %s", 1, 900, ["read_code"])
        log.info("investigate round %d: %d tokens, tools %s", 2, 1500, ["report_findings"])
        llm.calls, llm.cache_hits, llm.tokens = llm.calls + 2, llm.cache_hits + 1, llm.tokens + 2400
        return {"candidate_findings": [KEPT, DUPLICATE, WEAK]}

    async def validate(state, analysis, llm):
        if not state["candidate_findings"]:
            return {"final_findings": list(state["static_findings"]), "dropped_findings": []}
        llm.calls += 1
        return {"final_findings": [STATIC, KEPT], "dropped_findings": [
            DroppedFinding(finding=DUPLICATE, reason="duplicate of bandit B608 at shop/a.py:5"),
            DroppedFinding(finding=WEAK, reason="LLM check: speculative")]}

    def publish(*args, **kwargs):
        w.published += 1
        raise AssertionError("publish must never run in an eval")

    for name, fake in [("fetch_pr", fetch_pr), ("checkout", checkout), ("static_scan", static_scan),
                       ("investigate", investigate), ("validate", validate), ("publish", publish)]:
        monkeypatch.setattr(graph_module, name, fake)

    @asynccontextmanager
    async def servers(settings, workspace_dir):
        w.servers_opened += 1
        yield SimpleNamespace(github="gh", analysis="an")

    monkeypatch.setattr(run_eval, "open_servers", servers)

    w.sleeps = []

    async def sleep(seconds):
        w.sleeps.append(seconds)

    monkeypatch.setattr(run_eval, "_sleep", sleep)

    async def go(*labels, results=None, pause_seconds=0.0):
        results = results or {"stopped": None, "finished_at": None, "prs": []}
        return await run_eval.run(load_settings(env_file=None), w.llm, "o/r", list(labels), results, w.path,
                                  pause_seconds)

    w.go = go
    return w


# --- labels -------------------------------------------------------------------------------------------------------

def test_labels_file_is_valid_and_complete():
    labels = load_labels()

    assert labels.repo == "Himanshi0665/demo-repo" and [p.pr for p in labels.prs] == list(range(1, 16))
    assert Counter(p.set for p in labels.prs) == {"held_out": 12, "tuned": 3}
    assert Counter(b.category for p in labels.prs for b in p.bugs) == {
        "bug": 4, "security": 3, "error_handling": 3, "missing_test": 3}
    assert [p.pr for p in labels.prs if not p.bugs] == [14, 15]  # the clean PRs


@pytest.mark.parametrize("change", [
    lambda d: d["prs"].append(dict(d["prs"][0])),  # duplicate PR number
    lambda d: d["prs"][0].update(set="training"),
    lambda d: d["prs"][0].update(extra="x"),
    lambda d: d["prs"][0]["bugs"][0].update(category="style"),
    lambda d: d["prs"][0].update(head_sha="not-a-sha"),
])
def test_labels_validation_refuses_bad_data(change):
    data = load_labels().model_dump()
    change(data)

    with pytest.raises(ValidationError):
        Labels.model_validate(data)


def test_labels_are_loaded_with_safe_load(tmp_path):
    path = tmp_path / "labels.yaml"
    path.write_text("repo: !!python/object/apply:os.system ['echo hi']\nbase: main\nprs: []\n", encoding="utf-8")

    with pytest.raises(Exception, match="could not determine a constructor"):
        load_labels(path)


# --- the run ------------------------------------------------------------------------------------------------------

@pytest.mark.anyio
async def test_a_pr_is_recorded_stage_by_stage_and_never_published(world):
    results = await world.go(label(1, eval_set="tuned"))

    (pr,) = results["prs"]
    assert world.published == 0
    assert pr["status"] == "reviewed" and pr["error"] is None and pr["set"] == "tuned"
    assert pr["head_sha_matches"] is True and pr["head_sha"].startswith("abc1234")
    assert [f["line"] for f in pr["static_findings"]] == [5]
    assert [f["line"] for f in pr["candidate_findings"]] == [9, 5, 7]
    assert [(d["finding"]["line"], d["stage"]) for d in pr["dropped_findings"]] == [(5, "code_check"),
                                                                                    (7, "llm_check")]
    assert [f["line"] for f in pr["final_findings"]] == [5, 9]
    assert (pr["rounds"], pr["no_report_after_last_round"]) == (2, False)
    assert (pr["llm_calls"], pr["cache_hits"], pr["tokens"]) == (3, 1, 2400)
    assert results["finished_at"] is not None and results["stopped"] is None


@pytest.mark.anyio
async def test_no_findings_and_a_last_round_without_report_are_recorded(world):
    results = await world.go(label(2))

    (pr,) = results["prs"]
    assert pr["final_findings"] == [] and pr["candidate_findings"] == []
    assert pr["no_report_after_last_round"] is True and pr["rounds"] == 8


@pytest.mark.anyio
async def test_llm_counters_are_per_pr_not_running_totals(world):
    results = await world.go(label(2), label(1))  # PR 2: 8 calls, 800 tokens; then PR 1: 3 calls, 1 cached

    by_pr = {p["pr"]: (p["llm_calls"], p["cache_hits"], p["tokens"]) for p in results["prs"]}
    assert by_pr == {2: (8, 0, 800), 1: (3, 1, 2400)}


@pytest.mark.anyio
async def test_a_changed_head_sha_is_flagged(world):
    results = await world.go(label(3))

    assert results["prs"][0]["head_sha_matches"] is False


@pytest.mark.anyio
async def test_an_error_is_recorded_and_the_run_goes_on(world):
    results = await world.go(label(4), label(1))

    assert [(p["pr"], p["status"]) for p in results["prs"]] == [(1, "reviewed"), (4, "error")]
    assert results["prs"][1]["error"] == "RuntimeError: checkout exploded"
    assert results["prs"][1]["error_kind"] == "reviewer" and results["prs"][0]["error_kind"] is None
    assert results["prs"][1]["final_findings"] == [] and results["stopped"] is None


@pytest.mark.anyio
async def test_a_rate_limit_stops_the_run_and_the_partial_results_are_saved(world):
    results = await world.go(label(1), label(5), label(2))

    assert [p["pr"] for p in results["prs"]] == [1, 5]  # PR 2 was not tried
    assert results["stopped"].startswith("after PR #5: LLMError: groq rate limit reached (HTTP 429)")
    assert results["finished_at"] is None and results["prs"][1]["error_kind"] == "infrastructure"
    assert json.loads(world.path.read_text(encoding="utf-8")) == results


@pytest.mark.anyio
async def test_the_file_is_saved_after_every_pr(world, monkeypatch):
    sizes = []
    real_save = run_eval.save

    def recording_save(results, path):
        real_save(results, path)
        sizes.append(len(json.loads(path.read_text(encoding="utf-8"))["prs"]))

    monkeypatch.setattr(run_eval, "save", recording_save)

    await world.go(label(1), label(2))

    assert sizes[:2] == [1, 2] and world.servers_opened == 1  # the servers are started once per run


@pytest.mark.anyio
async def test_the_runner_pauses_only_after_a_pr_with_fresh_llm_calls(world):
    await world.go(label(1), label(4), label(2), pause_seconds=60)  # PR 1: calls; PR 4: none (fails first); PR 2

    assert world.sleeps == [60]  # before PR 4 only: not before the first PR, not after PR 4, not after the last


@pytest.mark.anyio
async def test_no_pause_by_default_in_run(world):
    await world.go(label(1), label(2))

    assert world.sleeps == []


# --- error kinds (rule for all of Phase 7: only infrastructure failures may be re-run) ---------------------------

PR4_ERROR = ("LLMError: groq refused the request (HTTP 400): Tool call validation failed: tool call validation "
             "failed: parameters for tool read_code did not match schema: errors: [missing properties: "
             "'start_line', 'end_line']")
PR8_ERROR = "LLMError: groq rate limit reached (HTTP 429) after 2 retries; try again later"


@pytest.mark.parametrize("error, kind", [
    (PR8_ERROR, "infrastructure"),
    ("LLMError: gemini is unavailable (HTTP 503) after 2 retries: high demand", "infrastructure"),
    ("LLMError: groq did not answer within 60s (2 retries)", "infrastructure"),
    ("LLMError: Could not reach groq (ConnectError)", "infrastructure"),
    ("LLMError: groq rejected the API key (HTTP 401). Check GROQ_API_KEY in .env.", "infrastructure"),
    (PR4_ERROR, "reviewer"),
    ("LLMError: Unexpected reply from groq", "reviewer"),
    ("RuntimeError: checkout exploded", "reviewer"),
])
def test_error_kind(error, kind):
    assert run_eval.error_kind(error) == kind


# --- prepare, resume and the freeze guard ------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_TESTONLY_eval_key_0123456789")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setattr(run_eval, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(run_eval, "_git", lambda *args: "unknown" if args[0] == "status" else "a" * 40)
    return load_settings(env_file=None)


def test_prepare_refuses_to_run_with_changed_prompts(env, monkeypatch):
    monkeypatch.setattr(run_eval, "prompt_fingerprint", lambda: "0" * 64)

    with pytest.raises(run_eval.EvalError, match="not the frozen ones"):
        run_eval.prepare(env, None, None, None, cache=True)


def test_prepare_starts_a_new_run_with_the_header(env):
    llm, repo, todo, results, path = run_eval.prepare(env, None, {4, 5, 6}, None, cache=True)

    assert repo == "Himanshi0665/demo-repo" and [p.pr for p in todo] == [4, 5, 6]
    assert path.parent == run_eval.RESULTS_DIR and path.name.startswith("groq-")
    assert results["prompt_fingerprint"] == run_eval.FROZEN_SHA256 and results["cache"] is True
    assert (results["provider"], results["model"], results["max_agent_rounds"]) == ("groq", "openai/gpt-oss-120b", 8)
    assert len(results["labels_sha256"]) == 64 and results["prs"] == [] and results["notes"] == []
    assert llm.cache_dir is not None


def test_no_cache_turns_the_cache_off(env):
    llm, *_ = run_eval.prepare(env, None, None, None, cache=False)

    assert llm.cache_dir is None


def test_prepare_refuses_unknown_prs(env):
    with pytest.raises(run_eval.EvalError, match=r"Not in labels.yaml: PR \[99\]"):
        run_eval.prepare(env, None, {1, 99}, None, cache=True)


def test_resume_retries_only_infrastructure_errors(env):
    *_, results, path = run_eval.prepare(env, None, None, None, cache=True)
    # saved before error kinds existed (like the first Groq run): no "error_kind", no "notes"
    del results["notes"]
    results["prs"] = [{"pr": 1, "status": "reviewed", "error": None},
                      {"pr": 4, "status": "error", "error": PR4_ERROR},
                      {"pr": 8, "status": "error", "error": PR8_ERROR}]
    results["stopped"] = "after PR #8: ..."
    run_eval.save(results, path)

    _, _, todo, resumed, same_path = run_eval.prepare(env, None, {1, 4, 8, 9}, path, cache=True)

    assert same_path == path and [p.pr for p in todo] == [8, 9]  # PR 4 is final, even when asked for
    assert [p.get("error_kind") for p in resumed["prs"]] == [None, "reviewer", "infrastructure"]
    assert run_eval.not_rerun(resumed) == [4]
    assert resumed["stopped"] is None and len(resumed["resumed_at"]) == 1 and resumed["notes"] == []


@pytest.mark.parametrize("key, value", [("provider", "gemini"), ("cache", False), ("labels_sha256", "x"),
                                        ("prompt_fingerprint", "y")])
def test_resume_refuses_a_different_run(env, key, value):
    *_, results, path = run_eval.prepare(env, None, None, None, cache=True)
    results[key] = value
    run_eval.save(results, path)

    with pytest.raises(run_eval.EvalError, match=f"Cannot resume .*{key} changed"):
        run_eval.prepare(env, None, None, path, cache=True)


def test_pause_seconds_flag():
    parser = run_eval.build_parser()

    assert parser.parse_args([]).pause_seconds is None  # main picks the provider default
    assert parser.parse_args(["--pause-seconds", "90"]).pause_seconds == 90
    assert run_eval.DEFAULT_PAUSE_SECONDS == {"groq": 60.0, "gemini": 0.0}
    for bad in ["-1", "601", "soon"]:
        with pytest.raises(SystemExit):
            parser.parse_args(["--pause-seconds", bad])


@pytest.mark.parametrize("text, numbers", [(None, None), ("4-15", set(range(4, 16))), ("1,3", {1, 3}),
                                           ("1-3,8", {1, 2, 3, 8})])
def test_parse_prs(text, numbers):
    assert run_eval.parse_prs(text) == numbers


@pytest.mark.anyio
async def test_results_hold_no_secrets(world, env):
    await world.go(label(1), label(4))

    text = world.path.read_text(encoding="utf-8")
    assert "TESTONLY" not in text and "gsk_" not in text and "github_pat_" not in text
