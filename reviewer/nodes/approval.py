"""Steps 6 and 7 (6.1): human_approval pauses the graph for my decision; publish is a stand-in until 6.3/6.4.

human_approval calls LangGraph's interrupt(). The graph's checkpointer saves the state, and the caller resumes
with Command(resume="approved" | "rejected") on the same thread_id. On resume LangGraph runs the node again from
its start, so nothing comes before interrupt() here (LangGraph docs: side effects before an interrupt must be
idempotent).

publish (stand-in, approved): with PUBLISH_DRY_RUN=true it posts nothing; the CLI says so. With
PUBLISH_DRY_RUN=false it refuses, because real publishing is built in 6.4.

Rule for 6.3-6.5 ("what you see is what gets posted"): the findings shown at the approval prompt are exactly the
ones published; nothing is re-run or changed in between.
"""

from typing import Any, get_args

from langgraph.types import interrupt

from reviewer.state import Approval, ReviewState

ANSWERS = frozenset(get_args(Approval))  # "approved", "rejected"


class PublishError(Exception):
    """Publishing is not possible (one clear line for the CLI)."""


def human_approval(state: ReviewState) -> dict[str, Any]:
    """Pause until the CLI resumes with "approved" or "rejected"."""
    answer = interrupt({"findings": len(state["final_findings"])})  # JSON-only payload, as the docs advise
    if answer not in ANSWERS:
        raise ValueError(f"approval must be one of {sorted(ANSWERS)}")  # only our CLI resumes: this is a bug
    return {"approval": answer}


def publish(state: ReviewState, dry_run: bool) -> dict[str, Any]:
    """Stand-in until 6.3 (dry-run output) and 6.4 (posting). Runs only after "approved"."""
    if not dry_run:
        raise PublishError("Real publishing comes in Sub-phase 6.4; set PUBLISH_DRY_RUN=true.")
    return {}
