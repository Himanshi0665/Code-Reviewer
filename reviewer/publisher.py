"""Formats the approved findings as one GitHub PR review (6.3): a summary plus inline comments. No network here.

What you see is what gets posted: the review is built only from final_findings (the findings shown at the approval
prompt, after any edits) and changed_lines. Nothing is re-run.

Inline or summary: a finding on a changed line of its file becomes an inline comment; any other finding (e.g. a
missing_test finding on a def line outside the diff) is listed in the summary, because GitHub can only attach review
comments to the diff. 6.4 posts the result as one review with event COMMENT (never APPROVE or REQUEST_CHANGES).

Safe to post (6.3 MUST): messages are written by the LLM (influenced by untrusted PR content, D14) or typed at the
edit prompt, and evidence and file paths come from the PR. Before they go into markdown:
- control and format characters (e.g. bidi overrides) are shown as escapes, like the terminal output (safe());
- in plain text, every ASCII punctuation character is backslash-escaped (CommonMark escapes, documented by GitHub),
  so links, images, HTML, headings, lists and tables in a message become plain text that reads the same;
- code (evidence, file paths) goes in code blocks and code spans whose fence is longer than any backtick run inside;
- every "@" gets a zero-width space after it, so "@name" is no longer a mention and nobody is notified.
GitHub's docs do not say whether the zero-width space stops a mention, or whether escaping stops bare-URL autolinks:
6.4 checks both in the rendered HTML of a posted review.
"""

import re
import string
from typing import get_args

from reviewer.state import Finding, Review, ReviewComment, ReviewState, Severity
from reviewer.text import safe

ZERO_WIDTH_SPACE = "\u200b"
EVENT = "COMMENT"  # GitHub does not let you approve or request changes on your own PR (the demo PRs are ours)
TITLE = "## Automated code review"
FOOTER = ("_Made by an automated reviewer (static analysis plus an LLM) and approved by a person before posting. "
          "Findings can be wrong._")
_PUNCTUATION = frozenset(string.punctuation)  # the ASCII punctuation characters CommonMark lets you escape
_SEVERITY_ORDER = {severity: i for i, severity in enumerate(get_args(Severity))}


def no_mentions(text: str) -> str:
    """Put a zero-width space after every "@", so no "@name" is a mention."""
    return text.replace("@", "@" + ZERO_WIDTH_SPACE)


def plain(text: str) -> str:
    """Untrusted text -> markdown that renders as the same plain text (no links, images, HTML or mentions)."""
    shown = safe(text, keep_newlines=True)
    escaped = "".join("\\" + char if char in _PUNCTUATION else char for char in shown)
    return no_mentions(escaped)


def _longest_backtick_run(text: str) -> int:
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def code_span(text: str) -> str:
    """Inline code; the fence is longer than any backtick run in the text (spaces keep edge backticks apart)."""
    shown = no_mentions(safe(text))
    ticks = "`" * (_longest_backtick_run(shown) + 1)
    return f"{ticks} {shown} {ticks}"


def code_block(text: str, language: str = "python") -> str:
    """A fenced code block; the fence is longer than any backtick run inside (GitHub: wrap ``` in ````)."""
    shown = no_mentions(safe(text, keep_newlines=True))
    fence = "`" * max(3, _longest_backtick_run(shown) + 1)
    return f"{fence}{language}\n{shown}\n{fence}"


def _order(finding: Finding) -> tuple[int, str, int]:
    return _SEVERITY_ORDER[finding.severity], finding.file, finding.line


def _heading(finding: Finding) -> str:
    rule = f" {finding.rule_id}" if finding.rule_id else ""
    return f"**{finding.severity} · {finding.category}** ({plain(finding.source + rule)})"


def _details(finding: Finding) -> str:
    return f"{plain(finding.message)}\n\n{code_block(finding.evidence)}"


def is_inline(finding: Finding, changed_lines: dict[str, list[int]]) -> bool:
    return finding.line in changed_lines.get(finding.file, ())


def _counts(findings: list[Finding]) -> str:
    parts = [f"{sum(f.severity == s for f in findings)} {s}" for s in _SEVERITY_ORDER
             if any(f.severity == s for f in findings)]
    return f"Found {len(findings)} issue(s): {', '.join(parts)}."


def build_review(state: ReviewState) -> Review:
    """final_findings -> the review to post. Needs at least one finding (the graph skips publish without any)."""
    findings = sorted(state["final_findings"], key=_order)
    changed_lines = state["changed_lines"]
    inline = [f for f in findings if is_inline(f, changed_lines)]
    elsewhere = [f for f in findings if not is_inline(f, changed_lines)]

    parts = [TITLE, _counts(findings)]
    if inline:
        parts.append(f"{len(inline)} of them as inline comments on the changed lines.")
    if elsewhere:
        parts.append("**Not on a changed line** (so listed here instead of inline):")
        parts += [f"{code_span(f.file)} line {f.line}: {_heading(f)}\n\n{_details(f)}" for f in elsewhere]
    parts.append(FOOTER)

    comments = [ReviewComment(path=f.file, line=f.line, body=f"{_heading(f)}\n\n{_details(f)}") for f in inline]
    return Review(body="\n\n".join(parts), comments=comments)


def format_dry_run(review: Review) -> str:
    """Exactly what would be posted, for the terminal (the CLI still passes it through safe())."""
    out = [f"--- Review summary (one review, event {EVENT}) ---", review.body]
    for comment in review.comments:
        out += [f"--- Inline comment on {comment.path} line {comment.line} (side RIGHT) ---", comment.body]
    out.append("--- End of review ---")
    return "\n".join(out)
