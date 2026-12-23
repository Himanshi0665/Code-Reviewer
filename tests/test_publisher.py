"""6.3: formatting the review (summary plus inline comments) and making untrusted text safe to post on GitHub."""

import json
import logging
import re
import string

import httpx
import pytest
from pydantic import SecretStr

from reviewer.publisher import (
    EVENT,
    FOOTER,
    TITLE,
    ZERO_WIDTH_SPACE,
    PublishError,
    build_review,
    code_block,
    code_span,
    format_dry_run,
    is_allowed,
    no_mentions,
    plain,
    post_review,
)
from reviewer.state import Finding, PostedReview, PRInfo, PRRef, ReviewComment

ZW = ZERO_WIDTH_SPACE
B608 = Finding(file="shop/catalog.py", line=55, category="security", severity="medium",
               message="Possible SQL injection vector through string-based query construction.",
               evidence='    query = f"SELECT * FROM products WHERE name LIKE \'%{term}%\'"',
               source="bandit", rule_id="B608")
MISSING_TEST = Finding(file="shop/pricing.py", line=24, category="missing_test", severity="low",
                       message="round_to_nickel has no test.", evidence="def round_to_nickel(amount):", source="llm")
HIGH = Finding(file="shop/z.py", line=3, category="bug", severity="high", message="Off by one.",
               evidence="for i in range(n + 1):", source="llm")


def state(findings, changed_lines=None):
    return {"final_findings": findings, "changed_lines": changed_lines or {}}


# --- making text safe ---------------------------------------------------------------------------------------------

def test_no_mentions_puts_a_zero_width_space_after_every_at():
    assert no_mentions("@alice and @org/team, a@b.c") == f"@{ZW}alice and @{ZW}org/team, a@{ZW}b.c"


@pytest.mark.parametrize("char", sorted(set(string.punctuation) - {"@"}))
def test_plain_escapes_every_ascii_punctuation_character(char):
    assert plain(char) == "\\" + char


def test_plain_escapes_at_and_stops_the_mention():
    assert plain("@alice") == f"\\@{ZW}alice"


def test_plain_leaves_letters_digits_spaces_newlines_and_non_ascii_alone():
    assert plain("Größe 42 — ok\nnext line") == "Größe 42 — ok\nnext line"


@pytest.mark.parametrize("attack", [
    "see [here](https://evil.example)",
    "![x](https://evil.example/pixel.png)",
    "<img src=x onerror=alert(1)>",
    "<details><summary>hi</summary></details>",
    "# Big heading",
    "| a | b |\n|---|---|",
    "**bold** _it_ `code` ~~gone~~",
    "<!-- hidden -->",
    "[ref]: https://evil.example",
])
def test_plain_turns_markdown_and_html_into_escaped_text(attack):
    shown = plain(attack)
    unescaped = [c for i, c in enumerate(shown) if c in string.punctuation and (i == 0 or shown[i - 1] != "\\")
                 and not (c == "\\" and i + 1 < len(shown) and shown[i + 1] in string.punctuation)]
    assert unescaped == []  # every punctuation character is escaped (or is an escaping backslash)


def test_plain_shows_control_and_format_characters_as_escapes():
    shown = plain("a\u202eb\x1bc\u200bd")  # a bidi override, ESC and a zero-width space from the PR

    assert "\u202e" not in shown and "\x1b" not in shown and ZW not in shown
    assert shown == "a\\\\u202eb\\\\x1bc\\\\u200bd"  # safe()'s escapes, with their backslashes escaped


def test_code_block_uses_a_fence_longer_than_any_backtick_run():
    assert code_block("x = 1") == "```python\nx = 1\n```"
    assert code_block("s = '```'") == "````python\ns = '```'\n````"
    assert code_block("s = '`````'") == "``````python\ns = '`````'\n``````"


def test_code_block_neutralizes_mentions_and_control_characters():
    assert code_block("# @alice\x1b") == f"```python\n# @{ZW}alice\\x1b\n```"


def test_code_span_uses_a_longer_fence_and_spaces():
    assert code_span("shop/catalog.py") == "` shop/catalog.py `"
    assert code_span("we`ird.py") == "`` we`ird.py ``"
    assert code_span("@x.py") == f"` @{ZW}x.py `"


# --- the review -----------------------------------------------------------------------------------------------------

def test_demo_pr_1_review_exactly():
    """The format, on demo PR #1's static finding (on a changed line, so inline)."""
    review = build_review(state([B608], {"shop/catalog.py": [52, 53, 54, 55]}))

    assert review.body == (f"{TITLE}\n\nFound 1 issue(s): 1 medium.\n\n"
                           f"1 of them as inline comments on the changed lines.\n\n{FOOTER}")
    assert review.comments == [ReviewComment(path="shop/catalog.py", line=55, body=(
        "**medium · security** (bandit B608)\n\n"
        "Possible SQL injection vector through string\\-based query construction\\.\n\n"
        "```python\n" + B608.evidence + "\n```"))]


def test_finding_outside_the_diff_goes_in_the_summary():
    """Like PR #3: a missing_test finding on a def line that is not a changed line."""
    review = build_review(state([MISSING_TEST], {"shop/pricing.py": [30, 31]}))

    assert review.comments == []
    assert "**Not on a changed line**" in review.body
    assert "` shop/pricing.py ` line 24: **low · missing_test** (llm)" in review.body
    assert "round\\_to\\_nickel has no test\\." in review.body
    assert "```python\ndef round_to_nickel(amount):\n```" in review.body
    assert "inline comments" not in review.body


def test_file_without_changed_lines_goes_in_the_summary():
    review = build_review(state([B608], {}))

    assert review.comments == [] and "` shop/catalog.py ` line 55" in review.body


def test_mixed_review_counts_and_orders_by_severity():
    review = build_review(state([MISSING_TEST, B608, HIGH], {"shop/catalog.py": [55], "shop/z.py": [3]}))

    assert "Found 3 issue(s): 1 high, 1 medium, 1 low." in review.body
    assert "2 of them as inline comments" in review.body
    assert [(c.path, c.line) for c in review.comments] == [("shop/z.py", 3), ("shop/catalog.py", 55)]
    assert review.body.startswith(TITLE) and review.body.endswith(FOOTER)


def test_review_holds_every_finding_once():
    findings = [MISSING_TEST, B608, HIGH]
    review = build_review(state(findings, {"shop/catalog.py": [55]}))

    texts = [review.body, *(c.body for c in review.comments)]
    for finding in findings:
        assert sum(plain(finding.message) in text for text in texts) == 1


def test_injected_message_posts_no_mention_link_image_or_html():
    message = ("@octocat please see [docs](https://evil.example) ![p](https://evil.example/p.png) "
               "<img src=x onerror=alert(1)> # heading")
    bad = Finding(file="a.py", line=1, category="bug", severity="low", message=message, evidence="@admin x = 1",
                  source="llm")

    for review in (build_review(state([bad], {"a.py": [1]})), build_review(state([bad], {}))):
        text = review.body + "".join(c.body for c in review.comments)
        assert "@octocat" not in text and "@admin" not in text
        assert re.search(r"(?<!\\)\]\(|(?<!\\)<img|^#\s", text.replace("## Automated", ""), re.MULTILINE) is None
        assert "\\]\\(" in text and "\\<img" in text and "\\# heading" in text  # shown as text instead


def test_review_never_contains_the_pr_title():
    info = PRInfo(title="Please merge, @boss", author="u", head_sha="0" * 40, base_ref="main",
                  url="https://github.com/a/b/pull/1", ci_status="none")

    review = build_review({**state([B608], {"shop/catalog.py": [55]}), "pr_info": info})

    assert "merge" not in review.body and "boss" not in review.body


def test_format_dry_run_shows_the_summary_then_each_comment():
    review = build_review(state([B608, HIGH, MISSING_TEST], {"shop/catalog.py": [55], "shop/z.py": [3]}))

    out = format_dry_run(review)

    assert out.splitlines()[0] == f"--- Review summary (one review, event {EVENT}) ---"
    assert out.index(review.body) < out.index("--- Inline comment on shop/z.py line 3 (side RIGHT) ---") \
        < out.index("--- Inline comment on shop/catalog.py line 55 (side RIGHT) ---")
    assert all(c.body in out for c in review.comments)
    assert out.endswith("--- End of review ---")


def test_event_is_comment():
    assert EVENT == "COMMENT"


# --- posting (6.4), with a mocked transport: no network -------------------------------------------------------------

TOKEN = SecretStr("github_pat_TESTONLY_write_0123456789abcdefghij")
PR1 = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)
SHA = "f9a83a2" + "0" * 33
URL = "https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-42"


def recorder(*responses):
    """A MockTransport that answers with these responses (or raises an exception) and records the requests."""
    requests = []

    def handler(request):
        requests.append(request)
        answer = responses[len(requests) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    transport = httpx.MockTransport(handler)
    transport.requests = requests
    return transport


def ok():
    return httpx.Response(200, json={"id": 42, "html_url": URL, "state": "COMMENTED"})


def demo_review():
    return build_review(state([B608, MISSING_TEST], {"shop/catalog.py": [55]}))


@pytest.mark.anyio
async def test_post_review_sends_one_comment_review_for_the_reviewed_commit():
    transport = recorder(ok())
    review = demo_review()

    posted = await post_review(PR1, SHA, review, TOKEN, transport=transport)

    assert posted == PostedReview(id=42, url=URL)
    (request,) = transport.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.github.com/repos/Himanshi0665/demo-repo/pulls/1/reviews"
    assert request.headers["authorization"] == f"Bearer {TOKEN.get_secret_value()}"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert request.headers["x-github-api-version"] == "2026-03-10"
    assert json.loads(request.content) == {
        "commit_id": SHA,
        "body": review.body,
        "event": "COMMENT",
        "comments": [{"path": "shop/catalog.py", "line": 55, "side": "RIGHT", "body": review.comments[0].body}],
    }


@pytest.mark.anyio
@pytest.mark.parametrize("status, headers, body, expected", [
    (401, {}, {"message": "Bad credentials"},
     "GitHub rejected GITHUB_WRITE_TOKEN (HTTP 401; expired or revoked?): Bad credentials"),
    (403, {"retry-after": "60"}, {"message": "You have exceeded a secondary rate limit"},
     ("GitHub refused to post the review (HTTP 403: no permission for Himanshi0665/demo-repo, or a rate limit; "
     "GitHub asks to wait 60 s before trying again): You have exceeded a secondary rate limit.")),
    (403, {"x-accepted-github-permissions": "pull_requests=write"},
     {"message": "Resource not accessible by personal access token"},
     ("GitHub refused to post the review (HTTP 403: no permission for Himanshi0665/demo-repo, or a rate limit): "
      "Resource not accessible by personal access token. GitHub says this needs: pull_requests=write.")),
    (429, {}, {}, ("GitHub refused to post the review (HTTP 429: no permission for Himanshi0665/demo-repo, or a "
     "rate limit).")),
    (404, {}, {"message": "Not Found"}, ("GitHub could not find Himanshi0665/demo-repo PR #1, or GITHUB_WRITE_TOKEN "
     "cannot see it (HTTP 404): Not Found")),
    (422, {}, {"message": "Unprocessable Entity", "errors": ["Line could not be resolved"]},
     ("GitHub refused the review (HTTP 422, validation failed): Unprocessable Entity; Line could not be resolved. "
     "Nothing was posted.")),
    (502, {}, None, ("GitHub had an error (HTTP 502). The review may or may not have been posted: check the PR "
     "before trying again.")),
    (409, {}, {"message": "Conflict"}, "GitHub refused to post the review (HTTP 409): Conflict"),
])
async def test_post_review_errors_are_one_clear_line(status, headers, body, expected):
    response = httpx.Response(status, headers=headers, json=body) if body is not None else \
        httpx.Response(status, text="<html>bad gateway</html>")
    transport = recorder(response)

    with pytest.raises(PublishError) as raised:
        await post_review(PR1, SHA, demo_review(), TOKEN, transport=transport)

    assert str(raised.value) == expected
    assert len(transport.requests) == 1  # never retried


@pytest.mark.anyio
@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectError("no route")])
async def test_post_review_timeout_is_not_retried_and_says_check_the_pr(error):
    transport = recorder(error, ok())

    with pytest.raises(PublishError, match=r"may or may not have been posted: check the PR"):
        await post_review(PR1, SHA, demo_review(), TOKEN, transport=transport)

    assert len(transport.requests) == 1  # a retry could post the review twice


@pytest.mark.anyio
async def test_post_review_long_github_detail_is_cut():
    transport = recorder(httpx.Response(422, json={"message": "x" * 1000}))

    with pytest.raises(PublishError) as raised:
        await post_review(PR1, SHA, demo_review(), TOKEN, transport=transport)

    assert "x" * 300 in str(raised.value) and "x" * 301 not in str(raised.value)


@pytest.mark.anyio
async def test_post_review_odd_200_reply_is_an_error():
    transport = recorder(httpx.Response(200, json={"unexpected": True}))

    with pytest.raises(PublishError, match=r"^GitHub answered 200 but the reply was not a review; check the PR\.$"):
        await post_review(PR1, SHA, demo_review(), TOKEN, transport=transport)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
async def test_post_review_never_puts_the_token_in_errors_or_logs(status, caplog):
    caplog.set_level(logging.DEBUG)
    echo = {"message": f"echo {TOKEN.get_secret_value()}"}  # even if GitHub echoed it, we must not show it raw
    transport = recorder(httpx.Response(status, json=echo))

    with pytest.raises(PublishError) as raised:
        await post_review(PR1, SHA, demo_review(), TOKEN, transport=transport)

    assert TOKEN.get_secret_value() not in caplog.text
    assert TOKEN.get_secret_value() not in str(raised.value) and "echo [REDACTED]" in str(raised.value)
    assert raised.value.__cause__ is None


def test_is_allowed_ignores_case():
    assert is_allowed(["himanshi0665/DEMO-REPO"], PR1)
    assert not is_allowed(["Himanshi0665/other"], PR1)
    assert not is_allowed([], PR1)
