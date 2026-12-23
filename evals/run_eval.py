"""Run the reviewer on every labeled PR, without approval and publish, and save the raw results as JSON (7.2).

    python -m evals.run_eval                      # all PRs in labels.yaml, LLM_PROVIDER from .env
    python -m evals.run_eval --provider gemini --prs 4-15
    python -m evals.run_eval --resume evals/results/groq-20261223T101500Z.json
    python -m evals.run_eval --pause-seconds 90  # wait between PRs (default: 60 s for Groq, 0 for Gemini)

No approval, no publish: each PR runs the normal graph once. It ends after validate (no findings) or pauses at
human_approval's interrupt, and the runner reads the state there and never resumes it, so publish cannot run.
The context also has dry_run=True and no write token.

What is saved per PR (for 7.3-7.5): every stage's findings (static, the LLM's candidates, the dropped ones with
their reason and stage, code_check or llm_check, and the final ones), the investigate rounds and whether the last
round ended without report_findings, LLM calls / cache hits / tokens, and wall time. A PR that fails is saved with
its error and the run goes on (rule for 7.3: report it as "not reviewed (error)", never drop it from the scores).
A rate-limit or API-key error stops the run (every next PR would fail too); --resume continues it later.

Each error has a kind (rule for all of Phase 7): "infrastructure" (rate limit, provider unavailable, timeout,
network, API key) may be re-run, so --resume retries it; "reviewer" (anything else, e.g. the model's malformed tool
call) is final, and --resume never re-runs it: re-running until it succeeds would be cherry-picking.
Groq allows 8K tokens per minute, so by default the runner waits 60 s after each PR that made fresh LLM calls.

The file is written after every PR. The run refuses to start if the prompts are not the frozen ones.
"""

import argparse
import asyncio
import json
import logging
import os

# subprocess: only "git rev-parse" and "git status" on this repo, with fixed arguments (like checkout.py).
import subprocess  # nosec B404
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from evals.labels import LABELS_PATH, LabeledPR, labels_sha256, load_labels
from evals.prompt_freeze import FROZEN_SHA256, prompt_fingerprint
from reviewer.config import Settings, load_settings
from reviewer.graph import ReviewContext, build_graph, new_checkpointer
from reviewer.llm import CACHE_DIR, LLM, LLMError, create_llm
from reviewer.logging_setup import setup_logging
from reviewer.mcp_clients import open_servers
from reviewer.nodes.validate import LLM_CHECK
from reviewer.state import PRRef, ReviewState

RESULTS_DIR = Path(__file__).parent / "results"
FORMAT_VERSION = 1
INVESTIGATE_LOGGER = "reviewer.nodes.investigate"
ROUND_PREFIX = "investigate round "
NO_REPORT_PREFIX = "investigate: no report_findings after"
STOP_MARKERS = ("(HTTP 429)", "rejected the API key")  # LLMError texts after which every next PR fails too
# LLMError texts (reviewer/llm.py) of failures outside the reviewer's behavior; any other error is "reviewer".
INFRASTRUCTURE_MARKERS = ("(HTTP 429)", "is unavailable (HTTP", "did not answer within", "Could not reach",
                          "rejected the API key")
DEFAULT_PAUSE_SECONDS = {"groq": 60.0, "gemini": 0.0}  # Gemini paces each request itself (5 per minute)
SAME_RUN_KEYS = ("provider", "model", "cache", "prompt_fingerprint", "labels_sha256", "repo")


class EvalError(Exception):
    """The run cannot start or resume (one clear line)."""


class _InvestigateLog(logging.Handler):
    """Collects investigate's log messages for the PR being reviewed (rounds, and a last round with no report)."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def error_kind(error: str) -> str:
    """"infrastructure" (may be re-run) or "reviewer" (final, never re-run). Unknown errors count as "reviewer"."""
    return "infrastructure" if any(marker in error for marker in INFRASTRUCTURE_MARKERS) else "reviewer"


async def review_without_publishing(context: ReviewContext, pr: PRRef) -> ReviewState:
    """One PR through the graph up to (not into) approval. Returns the state there; publish never runs."""
    graph = build_graph(checkpointer=new_checkpointer())
    config = {"configurable": {"thread_id": uuid.uuid4().hex}}
    result = await graph.ainvoke({"pr": pr}, config, context=context)
    if "__interrupt__" in result:  # paused for approval: read the state, never resume
        return (await graph.aget_state(config)).values
    return result


def _dump(findings: list[Any]) -> list[dict[str, Any]]:
    return [f.model_dump(mode="json") for f in findings]


def _dropped(state: ReviewState) -> list[dict[str, Any]]:
    return [{"finding": d.finding.model_dump(mode="json"), "reason": d.reason,
             "stage": "llm_check" if d.reason.startswith(LLM_CHECK) else "code_check"}
            for d in state.get("dropped_findings", [])]


def pr_record(label: LabeledPR, state: ReviewState | None, messages: list[str], llm: LLM,
              before: tuple[int, int, int], seconds: float, error: str | None) -> dict[str, Any]:
    calls, hits, tokens = before
    info = state.get("pr_info") if state else None
    head = info.head_sha if info else None
    return {
        "pr": label.pr,
        "set": label.set,
        "status": "error" if error else "reviewed",
        "error": error,
        "error_kind": error_kind(error) if error else None,
        "label_head_sha": label.head_sha,
        "head_sha": head,
        "head_sha_matches": head.startswith(label.head_sha) if head else None,
        "changed_files": list(state.get("changed_files", [])) if state else [],
        "static_findings": _dump(state.get("static_findings", [])) if state else [],
        "candidate_findings": _dump(state.get("candidate_findings", [])) if state else [],
        "dropped_findings": _dropped(state) if state else [],
        "final_findings": _dump(state.get("final_findings", [])) if state else [],
        "rounds": sum(m.startswith(ROUND_PREFIX) for m in messages),
        "no_report_after_last_round": any(m.startswith(NO_REPORT_PREFIX) for m in messages),
        "llm_calls": llm.calls - calls,
        "cache_hits": llm.cache_hits - hits,
        "tokens": llm.tokens - tokens,
        "seconds": round(seconds, 1),
    }


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(*args: str) -> str:
    done = subprocess.run(  # nosec B603 B607
        ["git", *args], cwd=Path(__file__).parent, capture_output=True, text=True, timeout=30, check=False)
    return done.stdout.strip() if done.returncode == 0 else "unknown"


def save(results: dict[str, Any], path: Path) -> None:
    """Write the results atomically (never a half-written file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(results, out, indent=1, ensure_ascii=True)
        out.write("\n")
    os.replace(tmp, path)


def parse_prs(text: str | None) -> set[int] | None:
    """"4-15" or "1,3,5" or "1-3,8" -> PR numbers; None -> all."""
    if not text:
        return None
    numbers: set[int] = set()
    for part in text.split(","):
        first, _, last = part.strip().partition("-")
        numbers.update(range(int(first), int(last or first) + 1))
    return numbers


def new_results(llm: LLM, labels_repo: str, settings: Settings, cache: bool) -> dict[str, Any]:
    return {
        "format": FORMAT_VERSION,
        "started_at": _now(),
        "finished_at": None,
        "resumed_at": [],
        "provider": llm.provider.name,
        "model": llm.model,
        "cache": cache,
        "prompt_fingerprint": prompt_fingerprint(),
        "labels_sha256": labels_sha256(LABELS_PATH),
        "repo": labels_repo,
        "max_agent_rounds": settings.max_agent_rounds,
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain", "--", ":!evals/results")),
        "stopped": None,
        "notes": [],
        "prs": [],
    }


_sleep = asyncio.sleep  # replaced in tests


async def run(settings: Settings, llm: LLM, labels_repo: str, todo: list[LabeledPR], results: dict[str, Any],
              path: Path, pause_seconds: float = 0.0) -> dict[str, Any]:
    """Review each PR in `todo`, saving after every PR. Stops early only on a rate-limit or API-key error.
    Waits `pause_seconds` before the next PR when the previous one made fresh LLM calls (not after cache hits)."""
    workspace = settings.workspace_dir.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    owner, name = labels_repo.split("/")
    handler = _InvestigateLog()
    log = logging.getLogger(INVESTIGATE_LOGGER)
    old_level = log.level
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    try:
        async with open_servers(settings, workspace) as servers:
            context = ReviewContext(github=servers.github, analysis=servers.analysis, workspace_dir=workspace,
                                    llm=llm, max_rounds=settings.max_agent_rounds, dry_run=True,
                                    allowed_repos=[], write_token=None)
            fresh_calls = 0
            for label in todo:
                if fresh_calls and pause_seconds > 0:
                    print(f"Waiting {pause_seconds:g} s (provider rate limit)...", flush=True)
                    await _sleep(pause_seconds)
                handler.messages.clear()
                before = (llm.calls, llm.cache_hits, llm.tokens)
                started = monotonic()
                state, error = None, None
                try:
                    state = await review_without_publishing(context, PRRef(owner=owner, repo=name, number=label.pr))
                except Exception as exc:  # noqa: BLE001 - recorded in the results; the run goes on (your answer 4)
                    error = f"{type(exc).__name__}: {exc}"
                record = pr_record(label, state, handler.messages, llm, before, monotonic() - started, error)
                fresh_calls = record["llm_calls"]
                results["prs"] = [p for p in results["prs"] if p["pr"] != label.pr] + [record]
                results["prs"].sort(key=lambda p: p["pr"])
                print(f"PR #{label.pr} ({label.set}): {record['status']}, {len(record['final_findings'])} final "
                      f"finding(s), {record['llm_calls']} call(s) +{record['cache_hits']} cached, "
                      f"{record['seconds']} s" + (f" - {record['error_kind']} error: {error}" if error else ""),
                      flush=True)
                if error and any(marker in error for marker in STOP_MARKERS):
                    results["stopped"] = f"after PR #{label.pr}: {error}"
                    save(results, path)
                    break
                save(results, path)
    finally:
        log.removeHandler(handler)
        log.setLevel(old_level)
    if not results["stopped"]:
        results["finished_at"] = _now()
    save(results, path)
    return results


def prepare(settings: Settings, provider: str | None, prs: set[int] | None, resume: Path | None,
            cache: bool) -> tuple[LLM, str, list[LabeledPR], dict[str, Any], Path]:
    """Check the freeze, load the labels, create the LLM, and start or reopen the results file."""
    if prompt_fingerprint() != FROZEN_SHA256:
        raise EvalError("The prompts are not the frozen ones (prompt fingerprint changed); refusing to run.")
    labels = load_labels()
    unknown = (prs or set()) - {p.pr for p in labels.prs}
    if unknown:
        raise EvalError(f"Not in labels.yaml: PR {sorted(unknown)}")
    llm = create_llm(settings.model_copy(update={"llm_cache": cache}), provider=provider, cache_dir=CACHE_DIR)
    if resume:
        results = json.loads(resume.read_text(encoding="utf-8"))
        current = new_results(llm, labels.repo, settings, cache)
        changed = [key for key in SAME_RUN_KEYS if results.get(key) != current[key]]
        if changed:
            raise EvalError(f"Cannot resume {resume.name}: {', '.join(changed)} changed since it started.")
        results["resumed_at"].append(_now())
        results["stopped"] = None
        results.setdefault("notes", [])
        for record in results["prs"]:  # records saved before error kinds existed: classify by their message
            if record["status"] == "error":
                record.setdefault("error_kind", error_kind(record["error"]))
        path = resume
    else:
        results = new_results(llm, labels.repo, settings, cache)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = RESULTS_DIR / f"{llm.provider.name}-{stamp}.json"
    done = {p["pr"] for p in results["prs"] if not retry(p)}
    todo = [p for p in labels.prs if (prs is None or p.pr in prs) and p.pr not in done]
    return llm, labels.repo, todo, results, path


def retry(record: dict[str, Any]) -> bool:
    """Only infrastructure errors are re-run (rule for all of Phase 7); reviewed PRs and reviewer errors are final."""
    return record["status"] == "error" and error_kind(record["error"]) == "infrastructure"


def not_rerun(results: dict[str, Any]) -> list[int]:
    return [p["pr"] for p in results["prs"] if p["status"] == "error" and not retry(p)]


def pause(text: str) -> float:
    seconds = float(text)
    if not 0 <= seconds <= 600:
        raise argparse.ArgumentTypeError("must be between 0 and 600")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.run_eval", description=__doc__.splitlines()[0])
    parser.add_argument("--provider", choices=["groq", "gemini"], help="default: LLM_PROVIDER from .env")
    parser.add_argument("--prs", help='which labeled PRs, e.g. "4-15" or "1,3" (default: all)')
    parser.add_argument("--resume", type=Path,
                        help="continue this results file (re-runs only PRs that failed from infrastructure)")
    parser.add_argument("--no-cache", action="store_true", help="fresh LLM calls only (default: the LLM cache is on)")
    parser.add_argument("--pause-seconds", type=pause,
                        help="wait between PRs that made LLM calls (default: 60 for Groq, 0 for Gemini)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging("INFO")
    try:
        settings = load_settings()
        llm, repo, todo, results, path = prepare(settings, args.provider, parse_prs(args.prs), args.resume,
                                                 cache=not args.no_cache)
        pause_seconds = args.pause_seconds
        if pause_seconds is None:
            pause_seconds = DEFAULT_PAUSE_SECONDS.get(llm.provider.name, 0.0)
        final = not_rerun(results)
        if final:
            print(f"Not re-run (failed from the reviewer's own behavior, final): PR {final}", flush=True)
        print(f"{len(todo)} PR(s) to review with {llm.provider.name} {llm.model}, cache "
              f"{'on' if not args.no_cache else 'off'}, pause {pause_seconds:g} s -> {path}", flush=True)
        results = asyncio.run(run(settings, llm, repo, todo, results, path, pause_seconds))
    except (EvalError, LLMError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    errors = sum(p["status"] == "error" for p in results["prs"])
    print(f"Saved {path}: {len(results['prs'])} PR(s), {errors} error(s)"
          + (f"; stopped {results['stopped']}" if results["stopped"] else ""))
    return 1 if results["stopped"] else 0


if __name__ == "__main__":
    sys.exit(main())
