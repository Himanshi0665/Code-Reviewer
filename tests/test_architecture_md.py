"""docs/architecture.md and README.md: the LangGraph flow diagram must name exactly the nodes of the real graph
(8.1), and the README's diagrams must be identical copies of docs/architecture.md's (8.2), so neither can drift from
reviewer/graph.py. The diagram is the first mermaid block after the "<!-- langgraph-flow"
marker; a node is a lowercase id defined with a shape at the start of a line, e.g. fetch_pr["..."]."""

import re
from pathlib import Path

from reviewer.graph import build_graph

ROOT = Path(__file__).resolve().parent.parent
ARCHITECTURE_MD = ROOT / "docs" / "architecture.md"
README_MD = ROOT / "README.md"
FLOW_MARKER = "<!-- langgraph-flow"
NODE = re.compile(r"^\s*([a-z][a-z0-9_]*)\s*[\[({]", re.MULTILINE)  # START / STOP (uppercase) are not graph nodes


def flow_nodes(text: str) -> set[str]:
    """The node ids of the flow diagram after the marker."""
    assert text.count(FLOW_MARKER) == 1, "exactly one langgraph-flow marker"
    after = text[text.index(FLOW_MARKER):]
    start = after.index("```mermaid") + len("```mermaid")
    block = after[start:after.index("```", start)]
    return set(NODE.findall(block))


def mermaid_blocks(text: str) -> list[str]:
    return re.findall(r"```mermaid\n.*?\n```", text, re.DOTALL)


def graph_nodes() -> set[str]:
    return set(build_graph().nodes) - {"__start__"}


def test_architecture_flow_names_exactly_the_graph_nodes():
    assert flow_nodes(ARCHITECTURE_MD.read_text(encoding="utf-8")) == graph_nodes()


def test_readme_flow_names_exactly_the_graph_nodes():
    assert flow_nodes(README_MD.read_text(encoding="utf-8")) == graph_nodes()


def test_readme_diagrams_are_identical_copies_of_architecture_md():
    architecture = mermaid_blocks(ARCHITECTURE_MD.read_text(encoding="utf-8"))

    assert len(architecture) == 2
    assert mermaid_blocks(README_MD.read_text(encoding="utf-8")) == architecture


def test_flow_nodes_reads_only_the_marked_block():
    text = ('```mermaid\nother["x"]\n```\n<!-- langgraph-flow -->\n```mermaid\nflowchart TD\n'
            '    START(["s"])\n    fetch_pr["1"]\n    human_approval{{"6"}}\n    fetch_pr --> STOP\n```\n'
            '```mermaid\nlater["y"]\n```\n')

    assert flow_nodes(text) == {"fetch_pr", "human_approval"}
