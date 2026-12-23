"""The reviewer graph: fetch_pr -> checkout -> static_scan -> investigate -> validate -> human_approval -> publish.

Human approval (6.1): human_approval pauses with LangGraph's interrupt(). The graph has a checkpointer (in memory:
the CLI process stays alive between the pause and the resume) whose serializer allows our model types
(CHECKPOINT_TYPES, 4.1). run_review asks the caller's `ask` function and resumes with Command(resume=answer) on the
same thread_id. The runtime context is not checkpointed, so it is passed again on resume (checked by experiment:
without it, runtime.context is None).

The two MCP sessions and the workspace reach the nodes through LangGraph's runtime context (4.5,
approved): "Runtime context passes dependencies into nodes without putting them in graph state"
(LangGraph docs, graph-api). Checked by experiment on langgraph 1.3.2: the context is not saved in
checkpoints (so a live session is fine there), and a sync node such as checkout runs in a worker
thread under `ainvoke`, so git does not block the MCP sessions.

The node functions keep their own signatures (tested on their own); the small wrappers below take
what each one needs from the context.
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command
from mcp import Client
from pydantic import SecretStr

from reviewer.config import Settings
from reviewer.llm import LLM
from reviewer.mcp_clients import open_servers
from reviewer.nodes.approval import human_approval, publish
from reviewer.nodes.checkout import checkout
from reviewer.nodes.fetch_pr import fetch_pr
from reviewer.nodes.investigate import investigate
from reviewer.nodes.static_scan import static_scan
from reviewer.nodes.validate import validate
from reviewer.state import CHECKPOINT_TYPES, Approval, PRRef, ReviewState

logger = logging.getLogger(__name__)

# Shows the paused state to a person and returns their decision: "approved", "rejected" or an edit (6.2).
Ask = Callable[[ReviewState], Approval | dict[str, Any]]


@dataclass(frozen=True)
class ReviewContext:
    """What the nodes need besides the state. Never part of the state or of a checkpoint."""

    github: Client
    analysis: Client
    workspace_dir: Path  # absolute
    llm: LLM  # created by the CLI, which prints its counters afterwards (5.6)
    max_rounds: int  # MAX_AGENT_ROUNDS (D8)
    dry_run: bool  # PUBLISH_DRY_RUN
    allowed_repos: list[str] = field(default_factory=list)  # ALLOWED_REPOS, checked again before posting (6.4)
    write_token: SecretStr | None = field(default=None, repr=False)  # GITHUB_WRITE_TOKEN, used only to post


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


async def _publish(state: ReviewState, runtime: Runtime[ReviewContext]) -> dict[str, Any]:
    context = runtime.context
    return await publish(state, context.dry_run, context.allowed_repos, context.write_token)


def _after_validate(state: ReviewState) -> str:
    """No findings: nothing to approve or publish (6.1, approved)."""
    return "human_approval" if state["final_findings"] else END


def _after_approval(state: ReviewState) -> str:
    """approved -> publish; rejected -> END; an edit (approval None) -> ask again, or END if nothing is left (6.2)."""
    if state["approval"] == "approved":
        return "publish"
    if state["approval"] is None and state["final_findings"]:
        return "human_approval"
    return END


def _after_fetch(state: ReviewState) -> str:
    """No Python files changed (or only deleted ones): nothing to check out or scan (4.6)."""
    return "checkout" if state["changed_files"] else END


def new_checkpointer() -> InMemorySaver:
    """In-memory checkpoints that restore our models as themselves (4.1 MUST: allow CHECKPOINT_TYPES)."""
    return InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES))


def build_graph(checkpointer: BaseCheckpointSaver | None = None) -> CompiledStateGraph:
    """START -> fetch_pr -> checkout -> static_scan -> investigate -> validate -> human_approval -> publish -> END.
    Shortcuts to END: no Python files (after fetch_pr), no findings (after validate), rejected (after approval).
    human_approval needs a checkpointer (run_review passes new_checkpointer())."""
    graph = StateGraph(ReviewState, context_schema=ReviewContext)
    graph.add_node("fetch_pr", _fetch_pr)
    graph.add_node("checkout", _checkout)
    graph.add_node("static_scan", _static_scan)
    graph.add_node("investigate", _investigate)
    graph.add_node("validate", _validate)
    graph.add_node("human_approval", human_approval)
    graph.add_node("publish", _publish)
    graph.add_edge(START, "fetch_pr")
    graph.add_conditional_edges("fetch_pr", _after_fetch, ["checkout", END])
    graph.add_edge("checkout", "static_scan")
    graph.add_edge("static_scan", "investigate")
    graph.add_edge("investigate", "validate")
    graph.add_conditional_edges("validate", _after_validate, ["human_approval", END])
    graph.add_conditional_edges("human_approval", _after_approval, ["publish", "human_approval", END])
    graph.add_edge("publish", END)
    return graph.compile(checkpointer=checkpointer)


async def run_review(settings: Settings, pr: PRRef, llm: LLM, ask: Ask) -> ReviewState:
    """Review one PR: start both MCP servers, run the graph, stop the servers. Returns the final state.

    When the graph pauses for approval, `ask` gets the paused state (what the person sees is exactly what publish
    gets) and its answer resumes the graph. `ask` is not called when there is nothing to approve.

    The workspace is created first, because the analysis server refuses to start without it (2.1).
    A relative WORKSPACE_DIR (the default ./workspace) is taken from the current folder.
    """
    workspace = settings.workspace_dir.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    async with open_servers(settings, workspace) as servers:
        context = ReviewContext(github=servers.github, analysis=servers.analysis, workspace_dir=workspace,
                                llm=llm, max_rounds=settings.max_agent_rounds, dry_run=settings.publish_dry_run,
                                allowed_repos=list(settings.allowed_repos), write_token=settings.github_write_token)
        graph = build_graph(checkpointer=new_checkpointer())
        config = {"configurable": {"thread_id": uuid.uuid4().hex}}
        result = await graph.ainvoke({"pr": pr}, config, context=context)
        while "__interrupt__" in result:  # paused again after every edit (6.2)
            answer = ask((await graph.aget_state(config)).values)
            result = await graph.ainvoke(Command(resume=answer), config, context=context)  # same context again
        return result
