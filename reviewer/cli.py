"""Command line: `python -m reviewer review <owner/repo> <pr_number>` (D12).

Findings go to stdout, logs to stderr. Every piece of PR text printed (title, author, file names, messages,
evidence, error details) goes through `safe()`, because PR content is untrusted (D14): a title or a line
of code could hold terminal control codes (e.g. ANSI escapes that rewrite the screen, or bidi overrides
that hide code), so they are shown as visible escapes like \\x1b.

The repo must be in ALLOWED_REPOS. That is checked before any server starts (4.5, approved).

Output (5.6): the final findings grouped by severity, then one line with the LLM calls, tokens and total time.
`--debug` adds the findings validate dropped, with their reasons.

Approval (6.1, 6.2): when there are findings, the report is printed with numbered findings and the CLI asks
"Publish this review? [y/n/e]" (y/yes/n/no/e/edit, any letter case; anything else asks again). `e` removes findings
by number and edits messages; the graph applies the edit and the updated report is shown before the next question.
End of input counts as "no", the safe answer. The time spent at the prompt is not part of "Total time".

Dry run (6.3): after "Approved", the review is printed exactly as it would be posted (summary, then each inline
comment), through safe(), so the zero-width spaces that stop @mentions show as \\u200b.

Real publishing (6.4, PUBLISH_DRY_RUN=false): GITHUB_WRITE_TOKEN is required before any server starts, the prompt
says "Post this review to GitHub? [y/n/e]", and after posting the CLI prints "Published: <link>".

Non-interactive mode (9.1, for the GitHub Action; see reviewer.ci):
- `python -m reviewer prepare <owner/repo> <pr> --out DIR` runs the same graph, with the same checks before it
  starts. Where `review` asks y/n/e, it saves the review that would be posted (DIR/review.json) and what a person
  should see before approving it (DIR/summary.md), then answers "rejected": prepare never posts.
- `python -m reviewer post <review.json>` checks the file and ALLOWED_REPOS, then posts exactly that review. It is a
  dry run (printed only) unless PUBLISH_DRY_RUN=false, which also needs GITHUB_WRITE_TOKEN.
- `python -m reviewer check-environment <file>` (9.2): reads GitHub's reply for the Action's approval environment and
  fails (exit 1) unless it has a required-reviewers rule, so the Action never posts without a person's approval.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Any

from pydantic import ValidationError

from reviewer.ci import (
    PreparedFileError,
    PreparedReview,
    check_environment,
    clear_outputs,
    format_summary,
    read_prepared,
    write_prepared,
    write_summary,
)
from reviewer.config import ConfigError, Settings, load_settings
from reviewer.graph import run_review
from reviewer.llm import LLM, LLMError, create_llm
from reviewer.logging_setup import setup_logging
from reviewer.mcp_clients import MCPConnectionError, MCPToolError
from reviewer.nodes.approval import PublishError
from reviewer.nodes.checkout import CheckoutError
from reviewer.nodes.fetch_pr import FetchPRError
from reviewer.nodes.static_scan import StaticScanError
from reviewer.publisher import build_review, format_dry_run, is_allowed, post_review
from reviewer.state import Approval, Finding, PRRef, Review, ReviewState
from reviewer.text import safe

# Errors with a clean, safe message of our own: printed as one line, exit code 1. Clearer wording per case
# comes in 4.6. Anything else is a bug and keeps its traceback.
KNOWN_ERRORS = (ConfigError, MCPConnectionError, MCPToolError, FetchPRError, CheckoutError, StaticScanError,
                LLMError, PublishError, PreparedFileError)
SEVERITIES = ("high", "medium", "low")


NO_PYTHON_FILES = "No Python files changed in this PR; nothing to review (only .py files are reviewed, D13)."
INTERRUPTED = "Interrupted: review stopped."
PROMPT = "Publish this review? [y/n/e] "  # dry run
REAL_PROMPT = "Post this review to GitHub? [y/n/e] "  # PUBLISH_DRY_RUN=false (6.4)
YES, NO, EDIT = frozenset({"y", "yes"}), frozenset({"n", "no"}), frozenset({"e", "edit"})
REMOVE_PROMPT = "Remove findings (numbers, e.g. 2 3; Enter for none): "
EDIT_PROMPT = "Edit a message: finding number (Enter when done): "
NOTHING_TO_PUBLISH = "Nothing to publish."
REJECTED = "Rejected: nothing was published."
APPROVED_DRY_RUN = "Approved. Dry run (PUBLISH_DRY_RUN=true): nothing was posted."
INTERRUPTED_EXIT_CODE = 130  # the usual exit code after Ctrl+C
PREPARED_NOT_POSTED = "Saved the review to {path} (not posted)."  # 9.1
PREPARED_NOTHING = "Nothing to post: no review file written."
POST_DRY_RUN = "Dry run (PUBLISH_DRY_RUN=true): nothing was posted."


class NotAllowedError(Exception):
    """The repo is not in ALLOWED_REPOS."""


def parse_pr(repo: str, number: int) -> PRRef:
    """`owner/repo` and a number -> PRRef. Raises ValueError with a short message."""
    owner, sep, name = repo.partition("/")
    if not sep:
        raise ValueError("repository must look like owner/repo")
    try:
        return PRRef(owner=owner, repo=name, number=number)
    except ValidationError:
        raise ValueError("invalid repository name or PR number") from None


def check_allowed(settings: Settings, pr: PRRef) -> None:
    if not is_allowed(settings.allowed_repos, pr):
        raise NotAllowedError(f"{pr.full_name} is not in ALLOWED_REPOS. Only repos listed there are reviewed: "
                              "add it to .env if it is your own or a public repo (D18).")


def display_order(findings: list[Finding]) -> list[int]:
    """Positions in `findings` in the order they are shown and numbered: severity (high first), file, line."""
    return sorted(range(len(findings)),
                  key=lambda i: (SEVERITIES.index(findings[i].severity), findings[i].file, findings[i].line))


def _finding_lines(number: int, f: Finding) -> list[str]:
    rule = f" {safe(f.rule_id)}" if f.rule_id else ""
    return [f"  [{number}] {safe(f.file)}:{f.line}  {f.category}  {f.source}{rule}", f"    {safe(f.message)}",
            *(f"    > {line}" for line in safe(f.evidence, keep_newlines=True).splitlines())]


def format_report(state: ReviewState, debug: bool = False) -> str:
    pr, info = state["pr"], state["pr_info"]
    lines = [
        f"{pr.full_name} PR #{pr.number}: {safe(info.title)}",
        (
            f"by {safe(info.author)}, head {info.head_sha[:7]}, CI {info.ci_status}, "
            f"{len(state['changed_files'])} Python file(s) changed"
        ),
        "",
    ]
    if not state["changed_files"]:  # the graph stopped after fetch_pr (4.6)
        lines.append(NO_PYTHON_FILES)
        return "\n".join(lines)
    findings = state["final_findings"]
    groups = {severity: [f for f in findings if f.severity == severity] for severity in SEVERITIES}
    if not findings:
        lines.append("Findings: none")
    else:
        counts = ", ".join(f"{len(groups[s])} {s}" for s in SEVERITIES)
        lines.append(f"Findings ({len(findings)}): {counts}")
        shown_severity = None
        for number, i in enumerate(display_order(findings), start=1):
            if findings[i].severity != shown_severity:
                shown_severity = findings[i].severity
                lines.append(shown_severity.upper())
            lines.extend(_finding_lines(number, findings[i]))
    if debug:
        dropped = state.get("dropped_findings", [])
        lines += ["", f"Dropped ({len(dropped)}):" if dropped else "Dropped: none"]
        for d in dropped:
            f = d.finding
            lines.append(f"  {safe(f.file)}:{f.line}  {f.category}  {f.source}: {safe(d.reason)}")
    return "\n".join(lines)


def _numbers(text: str) -> list[int] | None:
    """ "2 3" or "2,3" -> [2, 3]; None if anything else is in the text."""
    parts = [part for part in re.split(r"[\s,]+", text.strip()) if part]
    return [int(part) for part in parts] if all(part.isdigit() for part in parts) else None


def edit_dialog(findings: list[Finding], read: Callable[[str], str]) -> dict[str, Any]:
    """Ask which findings to remove and which messages to change, by the numbers shown in the report. Returns the
    edit for the graph, with 0-based positions in `findings` (6.2). Raises EOFError if input ends."""
    order = display_order(findings)  # number n is findings[order[n - 1]]
    count = len(order)
    while True:
        numbers = _numbers(read(REMOVE_PROMPT))
        if numbers is not None and all(1 <= n <= count for n in numbers):
            break
        print(f"Please give numbers from 1 to {count}, or press Enter.")
    removed = {order[n - 1] for n in numbers}
    messages: dict[int, str] = {}
    while True:
        text = read(EDIT_PROMPT).strip()
        if not text:
            break
        number = _numbers(text)
        if number is None or len(number) != 1 or not 1 <= number[0] <= count:
            print(f"Please give one number from 1 to {count}, or press Enter.")
            continue
        position = order[number[0] - 1]
        if position in removed:
            print(f"[{number[0]}] is being removed.")
            continue
        new = read(f"New message for [{number[0]}]: ").strip()
        if new:
            messages[position] = new
        else:
            print("Empty message: the old one is kept.")
    return {"remove": sorted(removed), "messages": [[i, text] for i, text in sorted(messages.items())]}


def ask_approval(state: ReviewState, debug: bool = False, read: Callable[[str], str] | None = None,
                 prompt: str = PROMPT) -> Approval | dict[str, Any]:
    """Print the report (escaped like every report, D14) and ask until the answer is yes, no or an edit."""
    read = read or input
    print(format_report(state, debug=debug))
    print()
    try:
        while True:
            answer = read(prompt).strip().lower()
            if answer in YES:
                return "approved"
            if answer in NO:
                return "rejected"
            if answer in EDIT:
                edit = edit_dialog(state["final_findings"], read)
                if edit["remove"] or edit["messages"]:
                    return edit
                print("No changes.")
                continue
            print("Please answer y, n or e.")
    except EOFError:  # stdin closed (e.g. piped input ran out): never publish without a yes
        print()
        print("No answer (end of input): treated as no.")
        return "rejected"


def outcome(state: ReviewState) -> str | None:
    """One line on what happened after the report (None when no Python files changed: the report says so)."""
    if not state["changed_files"]:
        return None
    if not state["final_findings"]:
        return NOTHING_TO_PUBLISH
    if "posted" in state:
        return f"Published: {safe(state['posted'].url)}"
    return APPROVED_DRY_RUN if state.get("approval") == "approved" else REJECTED


def format_stats(llm: LLM, seconds: float) -> str:
    return (f"LLM {llm.provider.name} {safe(llm.model)}: {llm.calls} call(s) (+{llm.cache_hits} from cache), "
            f"{llm.tokens:,} tokens. Total time {seconds:.1f} s.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m reviewer", description="Agentic code reviewer for Python PRs.")
    commands = parser.add_subparsers(dest="command", required=True)
    review = commands.add_parser("review", help="review one pull request")
    review.add_argument("repo", help="the repository, as owner/repo (must be in ALLOWED_REPOS)")
    review.add_argument("pr", type=int, help="the pull request number")
    review.add_argument("--debug", action="store_true", help="also show the dropped findings and why")
    prepare = commands.add_parser("prepare", help="review one pull request and save the review instead of asking")
    prepare.add_argument("repo", help="the repository, as owner/repo (must be in ALLOWED_REPOS)")
    prepare.add_argument("pr", type=int, help="the pull request number")
    prepare.add_argument("--out", required=True, type=Path, help="folder for review.json and summary.md")
    post = commands.add_parser("post", help="post a review saved by prepare (a dry run unless PUBLISH_DRY_RUN=false)")
    post.add_argument("file", type=Path, help="the review.json written by prepare")
    check = commands.add_parser("check-environment",
                                help="fail unless a GitHub environment (its API reply, saved to a file) requires a reviewer")
    check.add_argument("file", type=Path, help="GitHub's reply to GET /repos/{owner}/{repo}/environments/{name}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "prepare":
        return _prepare(args, parser)
    if args.command == "post":
        return _post(args)
    if args.command == "check-environment":
        return _check_environment(args)
    return _review(args, parser)


def _review(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    try:
        pr = parse_pr(args.repo, args.pr)
    except ValueError as exc:
        parser.error(str(exc))  # exits with code 2

    setup_logging("INFO")
    started = monotonic()
    waited = []  # seconds spent at the prompt; not part of the review time
    prompt = [PROMPT]  # REAL_PROMPT when PUBLISH_DRY_RUN=false (set once the settings are loaded)

    def ask(state: ReviewState) -> Approval | dict[str, Any]:
        asked_at = monotonic()
        try:
            return ask_approval(state, debug=args.debug, prompt=prompt[0])
        finally:
            waited.append(monotonic() - asked_at)

    try:
        settings = load_settings()
        check_allowed(settings, pr)  # before any server starts
        if not settings.publish_dry_run:  # real publishing: the write token must be there before the review runs
            settings.require("GITHUB_WRITE_TOKEN")
            prompt[0] = REAL_PROMPT
        llm = create_llm(settings)  # a missing API key is reported before any server starts
        state = asyncio.run(run_review(settings, pr, llm, ask))
    except (NotAllowedError, *KNOWN_ERRORS) as exc:
        print(f"Error: {safe(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # asyncio.run cancels the review first, so both servers are closed (4.6)
        print(INTERRUPTED, file=sys.stderr)
        return INTERRUPTED_EXIT_CODE
    if not waited:  # nothing to approve: the report was not shown yet
        print(format_report(state, debug=args.debug))
    line = outcome(state)
    if line:
        print(line if waited else f"\n{line}")
    if "review" in state and "posted" not in state:  # approved in a dry run: show what would be posted (6.3)
        print()
        print(safe(format_dry_run(state["review"]), keep_newlines=True))
    print()
    print(format_stats(llm, monotonic() - started - sum(waited)))
    return 0


def _prepare(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Run the review like `review`, but save the review for approval elsewhere instead of asking (9.1)."""
    try:
        pr = parse_pr(args.repo, args.pr)
    except ValueError as exc:
        parser.error(str(exc))  # exits with code 2

    setup_logging("INFO")
    started = monotonic()
    out_dir: Path = args.out
    reviews: list[Review] = []

    def save_instead_of_asking(state: ReviewState) -> Approval:
        reviews.append(build_review(state))  # exactly what publish would build from the paused state
        return "rejected"  # so the graph ends here: prepare never posts

    try:
        settings = load_settings()
        check_allowed(settings, pr)  # before any server starts, as in `review`
        llm = create_llm(settings)
        try:
            clear_outputs(out_dir)
        except OSError as exc:
            raise PreparedFileError(f"Cannot use the output folder {out_dir} ({type(exc).__name__}).") from None
        state = asyncio.run(run_review(settings, pr, llm, save_instead_of_asking))
    except (NotAllowedError, *KNOWN_ERRORS) as exc:
        print(f"Error: {safe(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(INTERRUPTED, file=sys.stderr)
        return INTERRUPTED_EXIT_CODE
    stats = format_stats(llm, monotonic() - started)
    review = reviews[-1] if reviews else None
    print(format_report(state))
    print()
    if review is not None:
        path = write_prepared(out_dir, PreparedReview(pr=pr, head_sha=state["pr_info"].head_sha, review=review))
        print(PREPARED_NOT_POSTED.format(path=safe(str(path))))
    else:
        print(PREPARED_NOTHING)
    write_summary(out_dir, format_summary(state, review, stats))
    print()
    print(stats)
    return 0


def _post(args: argparse.Namespace) -> int:
    """Post a review saved by `prepare`: exactly that review, once (9.1). A dry run unless PUBLISH_DRY_RUN=false."""
    setup_logging("INFO")
    try:
        settings = load_settings()
        prepared = read_prepared(args.file)
        check_allowed(settings, prepared.pr)
        print(f"{prepared.pr.full_name} PR #{prepared.pr.number}, head {prepared.head_sha[:7]}")
        if settings.publish_dry_run:
            print(safe(format_dry_run(prepared.review), keep_newlines=True))
            print(POST_DRY_RUN)
            return 0
        token = settings.require("GITHUB_WRITE_TOKEN")
        posted = asyncio.run(post_review(prepared.pr, prepared.head_sha, prepared.review, token))
    except (NotAllowedError, *KNOWN_ERRORS) as exc:
        print(f"Error: {safe(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(INTERRUPTED, file=sys.stderr)
        return INTERRUPTED_EXIT_CODE
    print(f"Published: {safe(posted.url)}")
    return 0


def _check_environment(args: argparse.Namespace) -> int:
    """The Action's approval gate (9.2): exit 1 unless the environment requires a reviewer."""
    try:
        report = check_environment(args.file)
    except PreparedFileError as exc:
        print(f"Error: {safe(str(exc))}", file=sys.stderr)
        return 1
    print(safe(report))
    return 0
