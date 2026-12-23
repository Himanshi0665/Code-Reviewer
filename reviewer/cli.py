"""Command line: `python -m reviewer review <owner/repo> <pr_number>` (D12).

Findings go to stdout, logs to stderr. Every piece of PR text printed (title, author, file names, messages,
evidence, error details) goes through `safe()`, because PR content is untrusted (D14): a title or a line
of code could hold terminal control codes (e.g. ANSI escapes that rewrite the screen, or bidi overrides
that hide code), so they are shown as visible escapes like \\x1b.

The repo must be in ALLOWED_REPOS. That is checked before any server starts (4.5, approved).

Output (5.6): the final findings grouped by severity, then one line with the LLM calls, tokens and total time.
`--debug` adds the findings validate dropped, with their reasons.

Approval (6.1): when there are findings, the report is printed and the CLI asks "Publish this review? [y/n]"
(y/yes/n/no, any letter case; anything else asks again). End of input counts as "no", the safe answer. The time
spent waiting for the answer is not part of "Total time".
"""

import argparse
import asyncio
import sys
import unicodedata
from collections.abc import Callable
from time import monotonic

from pydantic import ValidationError

from reviewer.config import ConfigError, Settings, load_settings
from reviewer.graph import run_review
from reviewer.llm import LLM, LLMError, create_llm
from reviewer.logging_setup import setup_logging
from reviewer.mcp_clients import MCPConnectionError, MCPToolError
from reviewer.nodes.approval import PublishError
from reviewer.nodes.checkout import CheckoutError
from reviewer.nodes.fetch_pr import FetchPRError
from reviewer.nodes.static_scan import StaticScanError
from reviewer.state import Approval, Finding, PRRef, ReviewState

# Errors with a clean, safe message of our own: printed as one line, exit code 1. Clearer wording per case
# comes in 4.6. Anything else is a bug and keeps its traceback.
KNOWN_ERRORS = (ConfigError, MCPConnectionError, MCPToolError, FetchPRError, CheckoutError, StaticScanError,
                LLMError, PublishError)
SEVERITIES = ("high", "medium", "low")


NO_PYTHON_FILES = "No Python files changed in this PR; nothing to review (only .py files are reviewed, D13)."
INTERRUPTED = "Interrupted: review stopped."
PROMPT = "Publish this review? [y/n] "
YES, NO = frozenset({"y", "yes"}), frozenset({"n", "no"})
NOTHING_TO_PUBLISH = "Nothing to publish."
REJECTED = "Rejected: nothing was published."
APPROVED_DRY_RUN = "Approved. Dry run (PUBLISH_DRY_RUN=true): nothing was posted."
INTERRUPTED_EXIT_CODE = 130  # the usual exit code after Ctrl+C


class NotAllowedError(Exception):
    """The repo is not in ALLOWED_REPOS."""


def safe(text: str, keep_newlines: bool = False) -> str:
    """Show control and format characters (Unicode Cc/Cf, e.g. ESC, bidi overrides) as escapes."""
    out = []
    for char in text:
        if (char == "\n" and keep_newlines) or unicodedata.category(char) not in ("Cc", "Cf"):
            out.append(char)
        else:
            out.append(char.encode("unicode_escape").decode("ascii"))
    return "".join(out)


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
    allowed = {repo.lower() for repo in settings.allowed_repos}  # GitHub names ignore case
    if pr.full_name.lower() not in allowed:
        raise NotAllowedError(f"{pr.full_name} is not in ALLOWED_REPOS. Only repos listed there are reviewed: "
                              "add it to .env if it is your own or a public repo (D18).")


def _finding_lines(f: Finding) -> list[str]:
    rule = f" {safe(f.rule_id)}" if f.rule_id else ""
    return [f"  {safe(f.file)}:{f.line}  {f.category}  {f.source}{rule}", f"    {safe(f.message)}",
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
        for severity in SEVERITIES:
            if groups[severity]:
                lines.append(severity.upper())
                for f in sorted(groups[severity], key=lambda f: (f.file, f.line)):
                    lines.extend(_finding_lines(f))
    if debug:
        dropped = state.get("dropped_findings", [])
        lines += ["", f"Dropped ({len(dropped)}):" if dropped else "Dropped: none"]
        for d in dropped:
            f = d.finding
            lines.append(f"  {safe(f.file)}:{f.line}  {f.category}  {f.source}: {safe(d.reason)}")
    return "\n".join(lines)


def ask_approval(state: ReviewState, debug: bool = False, read: Callable[[str], str] | None = None) -> Approval:
    """Print the report (escaped like every report, D14) and ask until the answer is yes or no."""
    print(format_report(state, debug=debug))
    print()
    while True:
        try:
            answer = (read or input)(PROMPT).strip().lower()
        except EOFError:  # stdin closed (e.g. piped input ran out): never publish without a yes
            print()
            print("No answer (end of input): treated as no.")
            return "rejected"
        if answer in YES:
            return "approved"
        if answer in NO:
            return "rejected"
        print("Please answer y or n.")


def outcome(state: ReviewState) -> str | None:
    """One line on what happened after the report (None when no Python files changed: the report says so)."""
    if not state["changed_files"]:
        return None
    if not state["final_findings"]:
        return NOTHING_TO_PUBLISH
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        pr = parse_pr(args.repo, args.pr)
    except ValueError as exc:
        parser.error(str(exc))  # exits with code 2

    setup_logging("INFO")
    started = monotonic()
    waited = []  # seconds spent at the prompt; not part of the review time

    def ask(state: ReviewState) -> Approval:
        asked_at = monotonic()
        try:
            return ask_approval(state, debug=args.debug)
        finally:
            waited.append(monotonic() - asked_at)

    try:
        settings = load_settings()
        check_allowed(settings, pr)  # before any server starts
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
    print()
    print(format_stats(llm, monotonic() - started - sum(waited)))
    return 0
