"""Formats the approved findings as one GitHub PR review (6.3) and posts it (6.4).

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

Posting (6.4): post_review() sends exactly one POST /repos/{owner}/{repo}/pulls/{n}/reviews (GitHub REST docs,
checked 2026-12-23): event COMMENT, commit_id = the head SHA that was reviewed (so the line numbers are the ones
you saw), inline comments with line + side RIGHT ("position" is closing down). It is never retried: after a
timeout GitHub may have posted it already, and a retry could post twice. A 422 (e.g. a line not in the diff) is
reported, not worked around, because moving comments would change what was approved. Every failure is one
PublishError line without the token.
"""

import re
import string
from typing import Any, get_args

import httpx
from pydantic import SecretStr

from reviewer.logging_setup import redact
from reviewer.state import (
    Finding,
    PostedReview,
    PRRef,
    Review,
    ReviewComment,
    ReviewState,
    Severity,
)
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


# --- posting (6.4) --------------------------------------------------------------------------------------------------

API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"  # the current REST API version in GitHub's docs (your answer 3)
TIMEOUT_SECONDS = 30.0
MAX_DETAIL_CHARS = 300  # GitHub's error text in our message is cut to this


class PublishError(Exception):
    """Publishing failed or is not allowed (one clear line for the CLI; never contains the token)."""


def is_allowed(allowed_repos: list[str], pr: PRRef) -> bool:
    """ALLOWED_REPOS check (GitHub names ignore case). The CLI checks it first; publish checks it again (6.4)."""
    return pr.full_name.lower() in {repo.lower() for repo in allowed_repos}


def review_payload(review: Review, head_sha: str) -> dict[str, Any]:
    return {
        "commit_id": head_sha,
        "body": review.body,
        "event": EVENT,
        "comments": [{"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body} for c in review.comments],
    }


def _detail(response: httpx.Response) -> str:
    """GitHub's message and errors from an error reply, short (the CLI escapes it with safe())."""
    try:
        data = response.json()
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    parts = [str(data["message"])] if data.get("message") else []
    for error in data.get("errors") or []:
        parts.append(str(error.get("message") or error) if isinstance(error, dict) else str(error))
    text = redact("; ".join(parts))  # a credential echoed back by GitHub is never shown
    return f": {text[:MAX_DETAIL_CHARS]}" if text else ""


def _error_for(response: httpx.Response, pr: PRRef) -> PublishError:
    status, detail = response.status_code, _detail(response)
    if status == 401:
        return PublishError(f"GitHub rejected GITHUB_WRITE_TOKEN (HTTP 401; expired or revoked?){detail}")
    if status in (403, 429):
        wait = response.headers.get("retry-after")
        later = f"; GitHub asks to wait {wait} s before trying again" if wait else ""
        # Sent for fine-grained tokens: the permissions this endpoint needs, e.g. "pull_requests=write".
        needed = response.headers.get("x-accepted-github-permissions")
        needs = f" GitHub says this needs: {needed[:MAX_DETAIL_CHARS]}." if needed else ""
        return PublishError(f"GitHub refused to post the review (HTTP {status}: no permission for {pr.full_name}, "
                            f"or a rate limit{later}){detail}.{needs}")
    if status == 404:
        return PublishError(f"GitHub could not find {pr.full_name} PR #{pr.number}, or GITHUB_WRITE_TOKEN cannot "
                            f"see it (HTTP 404){detail}")
    if status == 422:
        return PublishError(f"GitHub refused the review (HTTP 422, validation failed){detail}. Nothing was posted.")
    if status >= 500:
        return PublishError(f"GitHub had an error (HTTP {status}){detail}. The review may or may not have been "
                            "posted: check the PR before trying again.")
    return PublishError(f"GitHub refused to post the review (HTTP {status}){detail}")


async def post_review(pr: PRRef, head_sha: str, review: Review, token: SecretStr,
                      transport: httpx.AsyncBaseTransport | None = None) -> PostedReview:
    """Post the review: exactly one request, never retried. Raises PublishError."""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token.get_secret_value()}",
        "X-GitHub-Api-Version": API_VERSION,
    }
    path = f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews"
    async with httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=TIMEOUT_SECONDS,
                                 transport=transport) as client:
        try:
            response = await client.post(path, json=review_payload(review, head_sha))
        except httpx.HTTPError as exc:  # timeout or network error: the request may have reached GitHub
            raise PublishError(f"Could not reach GitHub ({type(exc).__name__}). The review may or may not have "
                               "been posted: check the PR before trying again.") from None
    if response.status_code != 200:  # the docs list 200 for this endpoint
        raise _error_for(response, pr)
    try:
        data = response.json()
        return PostedReview(id=data["id"], url=data["html_url"])
    except (ValueError, KeyError, TypeError) as exc:
        raise PublishError("GitHub answered 200 but the reply was not a review; check the PR.") from exc
