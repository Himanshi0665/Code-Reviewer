"""6.1: the human_approval and publish nodes. Pause/resume through the graph is tested in test_graph.py."""

import os
import subprocess
import sys

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from reviewer.graph import new_checkpointer
from reviewer.nodes.approval import ANSWERS, PublishError, human_approval, publish
from reviewer.state import Finding, ReviewState

FINDING = Finding(file="a.py", line=1, category="bug", severity="low", message="m", evidence="e", source="llm")


def test_answers_are_the_approval_values():
    assert ANSWERS == {"approved", "rejected"}


def test_publish_stand_in_does_nothing_in_dry_run():
    assert publish({"final_findings": [FINDING]}, dry_run=True) == {}


def test_publish_stand_in_refuses_real_publishing():
    with pytest.raises(PublishError, match=r"^Real publishing comes in Sub-phase 6\.4; set PUBLISH_DRY_RUN=true\.$"):
        publish({"final_findings": [FINDING]}, dry_run=False)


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
