"""6.5: safety tests for publishing, end to end.

Each test runs the real CLI (typed answers), the real graph, human_approval, the publish node and post_review.
Only the outside world is faked: the MCP servers, the nodes before approval (fixed findings) and GitHub (a
recording httpx transport). Real network access fails the test.

The layer-by-layer tests from 6.1-6.4 stay where they are (test_cli, test_graph, test_approval, test_publisher);
this file only covers what they could not: that nothing reaches GitHub's API unless it should.
"""

import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from reviewer import cli, publisher
from reviewer import graph as graph_module
from reviewer.config import load_settings
from reviewer.graph import run_review
from reviewer.publisher import (
    PublishError,
    build_review,
    is_allowed,
    plain,
    review_payload,
)
from reviewer.state import Finding, PRInfo, PRRef

REPO = "Himanshi0665/demo-repo"
PR1 = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)
SHA = "f9a83a2c88ab287eb1cb8a0e48f07b75d182da23"
WRITE_TOKEN = "github_pat_TESTONLY_safety_0123456789abcdefghij"
POSTED_URL = "https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-1"
HIGH = Finding(file="shop/catalog.py", line=55, category="security", severity="high", message="SQL built from input.",
               evidence="query = f\"SELECT {name}\"", source="bandit", rule_id="B608")
MEDIUM = Finding(file="shop/orders.py", line=68, category="error_handling", severity="medium",
                 message="json.loads can raise.", evidence="data = json.loads(raw)", source="llm")
LOW = Finding(file="shop/pricing.py", line=24, category="missing_test", severity="low",
              message="REMOVED-FINDING-MARKER has no test.", evidence="def round_to_nickel(cents):", source="llm")
CHANGED = {"shop/catalog.py": [55], "shop/orders.py": [68], "shop/pricing.py": [24]}
# The text posted to demo PR #3 in 6.4 (Post B); GitHub rendered its escaped form with no mention, link or image.
POST_B = ("@Himanshi0665 [link](https://example.com) https://example.com www.example.com "
          "![img](https://example.com/x.png) <img src=x>")
POST_B_ESCAPED = ("\\@\u200bHimanshi0665 \\[link\\]\\(https\\:\\/\\/example\\.com\\) https\\:\\/\\/example\\.com "
                  "www\\.example\\.com \\!\\[img\\]\\(https\\:\\/\\/example\\.com\\/x\\.png\\) \\<img src\\=x\\>")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Real CLI, graph, approval and publish; fake servers, early nodes and GitHub. Real mode unless a test changes it."""
    monkeypatch.chdir(tmp_path)  # no .env here
    for key in ("GITHUB_READ_TOKEN", "GITHUB_MCP_SERVER_PATH", "LLM_MODEL", "PUBLISH_DRY_RUN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ALLOWED_REPOS", REPO)
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_TESTONLY_safety_key_0123456789")
    monkeypatch.setenv("LLM_CACHE", "false")
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setenv("GITHUB_WRITE_TOKEN", WRITE_TOKEN)
    monkeypatch.setenv("PUBLISH_DRY_RUN", "false")

    w = SimpleNamespace(requests=[], answers=[], shown=[], servers_started=0)

    # --- the nodes before approval: fixed findings ---
    async def fetch_pr(state, github):
        info = PRInfo(title="Add exact name lookup", author="Himanshi0665", head_sha=SHA, base_ref="main",
                      url=f"https://github.com/{REPO}/pull/1", ci_status="success")
        return {"pr_info": info, "changed_files": sorted(CHANGED), "changed_lines": CHANGED}

    def checkout(state, workspace_dir):
        return {"repo_dir": "demo-repo"}

    async def static_scan(state, analysis):
        return {"static_findings": [HIGH]}

    async def investigate(state, analysis, llm, max_rounds):
        return {"candidate_findings": [MEDIUM, LOW]}

    async def validate(state, analysis, llm):
        return {"final_findings": [HIGH, MEDIUM, LOW], "dropped_findings": []}

    for name, fake in [("fetch_pr", fetch_pr), ("checkout", checkout), ("static_scan", static_scan),
                       ("investigate", investigate), ("validate", validate)]:
        monkeypatch.setattr(graph_module, name, fake)

    @asynccontextmanager
    async def servers(settings, workspace_dir):
        w.servers_started += 1
        yield SimpleNamespace(github="gh", analysis="an")

    monkeypatch.setattr(graph_module, "open_servers", servers)

    # --- GitHub: every request the publisher makes is recorded and answered 200 ---
    def github(request):
        w.requests.append(request)
        return httpx.Response(200, json={"id": 1, "html_url": POSTED_URL})

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(github)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(publisher.httpx, "AsyncClient", client)

    async def no_network(self, request):
        raise AssertionError(f"real network access: {request.method} {request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)

    # --- the person at the prompt ---
    def typed(prompt):
        if not w.answers:
            raise EOFError
        answer = w.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr("builtins.input", typed)

    real_ask = cli.ask_approval

    def ask(state, *args, **kwargs):  # records the findings shown at each question
        w.shown.append(list(state["final_findings"]))
        return real_ask(state, *args, **kwargs)

    monkeypatch.setattr(cli, "ask_approval", ask)

    def review(*answers, repo=REPO):
        w.answers[:] = list(answers)
        return cli.main(["review", repo, "1"])

    w.review = review
    return w


def posted_body(w):
    (request,) = w.requests
    return json.loads(request.content)


# --- 1. No publish without "y" ------------------------------------------------------------------------------------

@pytest.mark.parametrize("answers", [
    ["n"],
    ["no"],
    ["NO"],
    [],  # end of input
    ["", "maybe", "yess", "ok", "n"],  # anything else asks again
    ["e", "", "1", "Changed message.", "", "n"],  # edit, then no
    ["e", "3", ""],  # edit (remove [3]), then end of input
    ["e", "", "1", "Changed message.", ""],  # end of input after an edit
])
def test_no_request_reaches_github_without_yes(world, answers, capsys):
    assert world.review(*answers) == 0

    assert world.requests == []
    assert "Published" not in capsys.readouterr().out


def test_ctrl_c_at_the_prompt_reaches_no_github(world):
    assert world.review(KeyboardInterrupt()) == cli.INTERRUPTED_EXIT_CODE

    assert world.requests == []


@pytest.mark.parametrize("yes", ["y", "Y", "yes", " YES "])
def test_yes_posts_exactly_one_review(world, yes, capsys):
    assert world.review(yes) == 0

    assert len(world.requests) == 1
    assert world.requests[0].url.path == "/repos/Himanshi0665/demo-repo/pulls/1/reviews"
    assert f"Published: {POSTED_URL}" in capsys.readouterr().out


def test_every_review_needs_its_own_yes(world):
    assert world.review("y") == 0
    assert world.review("n") == 0  # a second review of the same PR is asked again

    assert len(world.requests) == 1


# --- 2. No publish to repos outside ALLOWED_REPOS -----------------------------------------------------------------

@pytest.mark.anyio
async def test_run_review_without_the_cli_check_still_refuses_a_repo_not_allowed(world, monkeypatch):
    monkeypatch.setenv("ALLOWED_REPOS", "Himanshi0665/other-repo")

    with pytest.raises(PublishError) as raised:
        await run_review(load_settings(), PR1, llm=object(), ask=lambda state: "approved")

    # str() is what the CLI prints (LangGraph adds a note about the node, which pytest's match would include)
    assert str(raised.value) == "Himanshi0665/demo-repo is not in ALLOWED_REPOS: nothing was posted."

    assert world.requests == []


@pytest.mark.parametrize("owner, repo", [
    ("Himanshi0665", "demo-repo-evil"),
    ("Himanshi0665", "demo-rep"),
    ("Himanshi0665", "demo_repo"),
    ("Himanshi0665", "demo-repo.git"),
    ("Himanshi066", "demo-repo"),
    ("Himanshi06650", "demo-repo"),
    ("other", "demo-repo"),
])
def test_lookalike_repos_are_not_allowed(owner, repo):
    assert not is_allowed([REPO], PRRef(owner=owner, repo=repo, number=1))


def test_unicode_lookalike_repo_is_refused_by_the_cli(world, capsys):
    lookalike = "Himanshi0665/d\u0435mo-repo"  # a Cyrillic "е" (U+0435) instead of "e"

    with pytest.raises(SystemExit) as exited:
        world.review("y", repo=lookalike)

    assert exited.value.code == 2
    assert "invalid repository name or PR number" in capsys.readouterr().err
    assert world.servers_started == 0 and world.requests == []


# --- 3. A dry run never calls the API -----------------------------------------------------------------------------

@pytest.mark.parametrize("setting", [None, "true", "TRUE"])
def test_dry_run_never_calls_the_api_even_with_yes_and_a_write_token(world, monkeypatch, setting, capsys):
    if setting is None:
        monkeypatch.delenv("PUBLISH_DRY_RUN")  # the default
    else:
        monkeypatch.setenv("PUBLISH_DRY_RUN", setting)

    assert world.review("y") == 0

    out = capsys.readouterr().out
    assert world.requests == []
    assert "Approved. Dry run (PUBLISH_DRY_RUN=true): nothing was posted." in out and "Review summary" in out


# --- 4. What you see is what gets posted --------------------------------------------------------------------------

def test_the_request_holds_exactly_the_findings_shown_last(world):
    """Remove [3] and edit [1]'s message at the prompt, see the result, then approve."""
    assert world.review("e", "3", "1", "Use a parameterized query.", "", "y") == 0

    first, last = world.shown
    assert first == [HIGH, MEDIUM, LOW]
    assert last == [HIGH.model_copy(update={"message": "Use a parameterized query."}), MEDIUM]
    assert posted_body(world) == review_payload(build_review({"final_findings": last, "changed_lines": CHANGED}), SHA)
    assert b"REMOVED" not in world.requests[0].content  # the removed finding is posted nowhere


# --- 5. Neutralizing mentions, links and markdown -----------------------------------------------------------------

def test_post_b_text_is_escaped_exactly_as_verified_on_github():
    """6.4 posted this text and GitHub's rendered HTML had no mention, link or image."""
    assert plain(POST_B) == POST_B_ESCAPED


def test_text_typed_at_the_edit_prompt_reaches_github_neutralized(world):
    assert world.review("e", "", "1", POST_B, "", "y") == 0

    body = posted_body(world)
    texts = [body["body"], *(comment["body"] for comment in body["comments"])]
    assert any(POST_B_ESCAPED in text for text in texts)
    for text in texts:  # no mention, and no link, image or tag that is not escaped
        assert "@Himanshi0665" not in text
        assert re.search(r"(?<!\\)\]\(|(?<!\\)<img|(?<!\\)!\[", text) is None
