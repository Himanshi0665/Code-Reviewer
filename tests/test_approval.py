"""6.1/6.2: the human_approval (with edits) and publish nodes. Pause/resume through the graph is tested in test_graph.py."""

import json
import os
import subprocess
import sys

import httpx
import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import SecretStr

from reviewer.graph import new_checkpointer
from reviewer.nodes.approval import (
    ANSWERS,
    BadEdit,
    PublishError,
    apply_edits,
    human_approval,
    publish,
)
from reviewer.publisher import build_review
from reviewer.state import Finding, PostedReview, PRInfo, PRRef, ReviewState

FINDING = Finding(file="a.py", line=1, category="bug", severity="low", message="m", evidence="e", source="llm")


def test_answers_are_the_approval_values():
    assert ANSWERS == {"approved", "rejected"}


PR = PRRef(owner="Himanshi0665", repo="demo-repo", number=1)
INFO = PRInfo(title="t", author="u", head_sha="a" * 40, base_ref="main",
              url="https://github.com/Himanshi0665/demo-repo/pull/1", ci_status="success")
STATE = {"pr": PR, "pr_info": INFO, "final_findings": [FINDING], "changed_lines": {FINDING.file: [FINDING.line]}}
TOKEN = SecretStr("github_pat_TESTONLY_node_0123456789abcdefghijkl")
ALLOWED = ["Himanshi0665/demo-repo"]
POSTED_URL = "https://github.com/Himanshi0665/demo-repo/pull/1#pullrequestreview-7"


def github(status=200):
    """A MockTransport standing in for GitHub; records every request."""
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"id": 7, "html_url": POSTED_URL})

    transport = httpx.MockTransport(handler)
    transport.requests = requests
    return transport


@pytest.mark.anyio
async def test_publish_returns_the_review_in_dry_run_and_makes_no_request():
    transport = github()

    assert await publish(STATE, True, ALLOWED, TOKEN, transport=transport) == {"review": build_review(STATE)}
    assert transport.requests == []


@pytest.mark.anyio
async def test_publish_posts_the_review_for_the_reviewed_commit():
    transport = github()

    result = await publish(STATE, False, ALLOWED, TOKEN, transport=transport)

    assert result == {"review": build_review(STATE), "posted": PostedReview(id=7, url=POSTED_URL)}
    (request,) = transport.requests
    body = json.loads(request.content)
    assert body["commit_id"] == "a" * 40 and body["body"] == build_review(STATE).body
    assert request.url.path == "/repos/Himanshi0665/demo-repo/pulls/1/reviews"


@pytest.mark.anyio
@pytest.mark.parametrize("allowed", [[], ["Himanshi0665/other-repo"], ["someone/demo-repo"]])
async def test_publish_refuses_a_repo_outside_allowed_repos_before_any_request(allowed):
    transport = github()

    with pytest.raises(PublishError, match=r"^Himanshi0665/demo-repo is not in ALLOWED_REPOS: nothing was posted\.$"):
        await publish(STATE, False, allowed, TOKEN, transport=transport)

    assert transport.requests == []


@pytest.mark.anyio
async def test_publish_without_a_write_token_makes_no_request():
    transport = github()

    with pytest.raises(PublishError, match=r"^Missing required setting: GITHUB_WRITE_TOKEN"):
        await publish(STATE, False, ALLOWED, None, transport=transport)

    assert transport.requests == []


@pytest.mark.anyio
async def test_publish_passes_github_errors_on():
    with pytest.raises(PublishError, match=r"HTTP 422"):
        await publish(STATE, False, ALLOWED, TOKEN, transport=github(422))


def approval_only_graph():
    graph = StateGraph(ReviewState)
    graph.add_node("human_approval", human_approval)
    graph.add_edge(START, "human_approval")
    graph.add_edge("human_approval", END)
    return graph.compile(checkpointer=new_checkpointer())


def test_pause_shows_the_number_of_findings_and_resume_sets_approval():
    graph, config = approval_only_graph(), {"configurable": {"thread_id": "t"}}

    paused = graph.invoke({"final_findings": [FINDING, FINDING]}, config)
    (pause,) = paused["__interrupt__"]
    resumed = graph.invoke(Command(resume="rejected"), config)

    assert pause.value == {"findings": 2}
    assert resumed["approval"] == "rejected"


# (resume=None is left out: langgraph 1.3.2 fails on it inside its own code, UnboundLocalError; never sent by us)
@pytest.mark.parametrize("bad", ["y", "yes", True, "APPROVED", ""])
def test_only_the_two_approval_values_are_accepted(bad):
    graph, config = approval_only_graph(), {"configurable": {"thread_id": "t"}}
    graph.invoke({"final_findings": [FINDING]}, config)

    with pytest.raises(ValueError, match="approval must be one of"):
        graph.invoke(Command(resume=bad), config)


STRICT_CHECK = """
from reviewer.graph import new_checkpointer
from reviewer.state import DroppedFinding, Finding
f = Finding(file="a.py", line=1, category="bug", severity="low", message="m", evidence="e", source="llm")
serde = new_checkpointer().serde
for value in (f, DroppedFinding(finding=f, reason="r")):
    print(type(serde.loads_typed(serde.dumps_typed(value))).__name__)
"""


def test_checkpointer_allows_our_model_types_in_strict_mode():
    # 4.1 MUST: the run's checkpointer allows CHECKPOINT_TYPES. In strict mode (LangGraph's future default) a type
    # that is not allowed silently comes back as a dict. Strict mode is read at import, so a fresh process is used.
    env = {**os.environ, "LANGGRAPH_STRICT_MSGPACK": "true"}
    done = subprocess.run([sys.executable, "-c", STRICT_CHECK], capture_output=True, text=True, env=env, timeout=60,
                          check=False)

    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["Finding", "DroppedFinding"]


# --- 6.2: edits ---------------------------------------------------------------------------------------------------

A = Finding(file="a.py", line=1, category="bug", severity="high", message="first", evidence="x = 1", source="llm")
B = Finding(file="b.py", line=5, category="security", severity="medium", message="second", evidence="eval(s)",
            source="bandit", rule_id="B307")
C = Finding(file="c.py", line=9, category="missing_test", severity="low", message="third", evidence="def f():",
            source="llm")


def test_edit_removes_findings():
    assert apply_edits([A, B, C], {"remove": [0, 2]}) == [B]


def test_edit_replaces_a_message_and_nothing_else():
    (edited,) = apply_edits([B], {"messages": [[0, "Use ast.literal_eval instead of eval."]]})

    assert edited.message == "Use ast.literal_eval instead of eval."
    assert edited.model_dump(exclude={"message"}) == B.model_dump(exclude={"message"})  # file, line, evidence, ...


def test_edit_removes_and_replaces_together():
    assert [f.message for f in apply_edits([A, B, C], {"remove": [1], "messages": [[2, "new"]]})] == ["first", "new"]


def test_empty_edit_changes_nothing():
    assert apply_edits([A, B], {}) == [A, B]


@pytest.mark.parametrize("edit, error", [
    ({"remove": [3]}, "no finding at position 3"),
    ({"remove": [-1]}, "no finding at position -1"),
    ({"remove": [True]}, "no finding at position True"),
    ({"messages": [[5, "x"]]}, "no finding at position 5"),
    ({"remove": [1], "messages": [[1, "x"]]}, "removed and edited"),
    ({"messages": [[0, "   "]]}, "not valid"),
    ({"messages": [[0, 7]]}, r"\[position, text\]"),
    ({"messages": [[0]]}, r"\[position, text\]"),
    ({"remove": "0"}, "must be lists"),
    ({"remove": [0], "file": "x.py"}, "only 'remove' and 'messages'"),  # no other field can be changed
    (["remove", 0], "only 'remove' and 'messages'"),
])
def test_bad_edits_are_refused(edit, error):
    with pytest.raises(BadEdit, match=error):
        apply_edits([A, B, C], edit)


def test_human_approval_returns_the_edited_findings_and_no_decision():
    graph, config = approval_only_graph(), {"configurable": {"thread_id": "t"}}
    graph.invoke({"final_findings": [A, B]}, config)

    result = graph.invoke(Command(resume={"remove": [0], "messages": []}), config)

    assert result["final_findings"] == [B] and result["approval"] is None
