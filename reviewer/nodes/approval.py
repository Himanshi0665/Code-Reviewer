"""Steps 6 and 7 (6.1-6.3): human_approval pauses the graph for my decision; publish formats the review (posting: 6.4).

human_approval calls LangGraph's interrupt(). The graph's checkpointer saves the state, and the caller resumes
with Command(resume="approved" | "rejected") on the same thread_id. On resume LangGraph runs the node again from
its start, so nothing comes before interrupt() here (LangGraph docs: side effects before an interrupt must be
idempotent).

Edits (6.2): the resume value can also be an edit, {"remove": [i, ...], "messages": [[i, "text"], ...]}, with
0-based positions in final_findings (the CLI maps the numbers it shows to these). An edit may only remove findings
or replace a message, so file, line, evidence and category never change (inline comments stay on diff lines). The
node returns the edited findings with approval None, and the graph comes back to this node (a conditional edge,
not a loop around interrupt(): LangGraph's advice), so the edited findings are shown before the next question.

publish (6.3): builds the review (reviewer.publisher) from final_findings. With PUBLISH_DRY_RUN=true it posts
nothing and returns the review for the CLI to print. With PUBLISH_DRY_RUN=false it refuses, because real publishing
is built in 6.4.

Rule for 6.3-6.5 ("what you see is what gets posted"): the findings shown at the approval prompt are exactly the
ones published; nothing is re-run or changed in between.
"""

from typing import Any, get_args

from langgraph.types import interrupt
from pydantic import ValidationError

from reviewer.publisher import build_review
from reviewer.state import Approval, Finding, ReviewState

ANSWERS = frozenset(get_args(Approval))  # "approved", "rejected"


class PublishError(Exception):
    """Publishing is not possible (one clear line for the CLI)."""


class BadEdit(ValueError):
    """An edit from the CLI is not valid (only our CLI sends edits, so this is a bug)."""


def _position(value: Any, count: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < count:
        raise BadEdit(f"no finding at position {value!r}")
    return value


def apply_edits(findings: list[Finding], edit: Any) -> list[Finding]:
    """The findings after an edit: some removed, some messages replaced. Raises ValueError for a bad edit (only our
    CLI sends edits, so that is a bug)."""
    if not isinstance(edit, dict) or set(edit) - {"remove", "messages"}:
        raise BadEdit("an edit has only 'remove' and 'messages'")
    remove, messages = edit.get("remove", []), edit.get("messages", [])
    if not isinstance(remove, list) or not isinstance(messages, list):
        raise BadEdit("'remove' and 'messages' must be lists")
    removed = {_position(i, len(findings)) for i in remove}
    new_messages: dict[int, str] = {}
    for item in messages:
        if not isinstance(item, list) or len(item) != 2 or not isinstance(item[1], str):
            raise BadEdit("each message edit is [position, text]")
        i = _position(item[0], len(findings))
        if i in removed:
            raise BadEdit(f"finding at position {i} is removed and edited")
        new_messages[i] = item[1]
    edited = []
    for i, finding in enumerate(findings):
        if i in removed:
            continue
        if i in new_messages:
            try:  # rebuilt through the model, so the message is checked (not blank) like any other
                finding = Finding(**{**finding.model_dump(), "message": new_messages[i]})
            except ValidationError:
                raise BadEdit(f"the new message for position {i} is not valid (blank?)") from None
        edited.append(finding)
    return edited


def human_approval(state: ReviewState) -> dict[str, Any]:
    """Pause until the CLI resumes with "approved", "rejected" or an edit (then the graph comes back here)."""
    answer = interrupt({"findings": len(state["final_findings"])})  # JSON-only payload, as the docs advise
    if isinstance(answer, dict):
        return {"final_findings": apply_edits(state["final_findings"], answer), "approval": None}
    if answer not in ANSWERS:
        raise ValueError(f"approval must be one of {sorted(ANSWERS)} or an edit")  # only our CLI resumes: a bug
    return {"approval": answer}


def publish(state: ReviewState, dry_run: bool) -> dict[str, Any]:
    """Formats the review from final_findings (6.3); posting comes in 6.4. Runs only after "approved".

    Dry run: returns the review for the CLI to print and posts nothing."""
    if not dry_run:
        raise PublishError("Real publishing comes in Sub-phase 6.4; set PUBLISH_DRY_RUN=true.")
    return {"review": build_review(state)}
