"""The reviewer graph: fetch_pr -> checkout -> static_scan -> investigate -> validate (steps 1-5; 6-7 in Phase 6).

The two MCP sessions and the workspace reach the nodes through LangGraph's runtime context (4.5,
approved): "Runtime context passes dependencies into nodes without putting them in graph state"
(LangGraph docs, graph-api). Checked by experiment on langgraph 1.3.2: the context is not saved in
checkpoints (so a live session is fine there), and a sync node such as checkout runs in a worker
thread under `ainvoke`, so git does not block the MCP sessions.

The node functions keep their own signatures (tested on their own); the small wrappers below take
what each one needs from the context.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from mcp import Client

from reviewer.config import Settings
from reviewer.llm import LLM
from reviewer.mcp_clients import open_servers
from reviewer.nodes.checkout import checkout
from reviewer.nodes.fetch_pr import fetch_pr
from reviewer.nodes.investigate import investigate
from reviewer.nodes.static_scan import static_scan
from reviewer.nodes.validate import validate
from reviewer.state import PRRef, ReviewState

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReviewContext:
    """What the nodes need besides the state. Never part of the state or of a checkpoint."""

    github: Client
    analysis: Client
    workspace_dir: Path  # absolute
    llm: LLM  # created by the CLI, which prints its counters afterwards (5.6)
    max_rounds: int  # MAX_AGENT_ROUNDS (D8)


async def _fetch_pr(state: ReviewState, runtime: Runtime[ReviewContext]) -> dict[str, Any]:
    return await fetch_pr(state, runtime.context.github)


def _checkout(state: ReviewState, runtime: Runtime[ReviewContext]) -> dict[str, Any]:
    return checkout(state, runtime.context.workspace_dir)


async def _static_scan(state: ReviewState, runtime: Runtime[ReviewContext]) -> dict[str, Any]:
    return await static_scan(state, runtime.context.analysis)


async def _investigate(state: ReviewState, runtime: Runtime[ReviewContext]) -> dict[str, Any]:
    return await investigate(state, runtime.context.analysis, runtime.context.llm, runtime.context.max_rounds)


async def _validate(state: ReviewState, runtime: Runtime[ReviewContext]) -> dict[str, Any]:
    return await validate(state, runtime.context.analysis, runtime.context.llm)


def _after_fetch(state: ReviewState) -> str:
    """No Python files changed (or only deleted ones): nothing to check out or scan (4.6)."""
    return "checkout" if state["changed_files"] else END


def build_graph() -> CompiledStateGraph:
    """START -> fetch_pr -> checkout -> static_scan -> investigate -> validate -> END, or fetch_pr -> END when no
    Python files changed. No checkpointer yet (6.1)."""
    graph = StateGraph(ReviewState, context_schema=ReviewContext)
    graph.add_node("fetch_pr", _fetch_pr)
    graph.add_node("checkout", _checkout)
    graph.add_node("static_scan", _static_scan)
    graph.add_node("investigate", _investigate)
    graph.add_node("validate", _validate)
    graph.add_edge(START, "fetch_pr")
    graph.add_conditional_edges("fetch_pr", _after_fetch, ["checkout", END])
    graph.add_edge("checkout", "static_scan")
    graph.add_edge("static_scan", "investigate")
    graph.add_edge("investigate", "validate")
    graph.add_edge("validate", END)
    return graph.compile()


async def run_review(settings: Settings, pr: PRRef, llm: LLM) -> ReviewState:
    """Review one PR: start both MCP servers, run the graph, stop the servers. Returns the final state.

    The workspace is created first, because the analysis server refuses to start without it (2.1).
    A relative WORKSPACE_DIR (the default ./workspace) is taken from the current folder.
    """
    workspace = settings.workspace_dir.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    async with open_servers(settings, workspace) as servers:
        context = ReviewContext(github=servers.github, analysis=servers.analysis, workspace_dir=workspace,
                                llm=llm, max_rounds=settings.max_agent_rounds)
        return await build_graph().ainvoke({"pr": pr}, context=context)
