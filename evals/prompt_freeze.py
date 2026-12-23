"""Proof that the prompts are frozen for the Phase 7 evaluation (7.1).

prompt_fingerprint() is a SHA-256 over everything the LLM sees that we wrote: the system prompts, the tool
definitions, the fixed nudge texts, what the two message builders produce for a fixed sample (so a change to how
a message is built counts too), the limits that decide how much code the LLM sees, and the default models.
tests/test_prompt_freeze.py checks it against the hash recorded when the prompts were frozen, before the
held-out eval PRs (#4-#15) were created. Any change to that text fails the test.

Print it: python -m evals.prompt_freeze
"""

import hashlib
import json
from typing import Any

from reviewer.config import Settings
from reviewer.llm import PROVIDERS, TEMPERATURE
from reviewer.nodes import investigate, validate
from reviewer.prompts import (
    INVESTIGATE_SYSTEM,
    JUDGE_SYSTEM,
    JUDGE_TOOL,
    REPORT_FINDINGS_TOOL,
    investigate_user_message,
    judge_user_message,
    number_lines,
)
from reviewer.state import Finding, PRInfo

# Recorded on 2026-12-23, before the held-out eval PRs (#4-#15) were created (commit 53da39f, tag prompts-frozen).
# Do not change it during Phase 7 (tests/test_prompt_freeze.py, and evals/run_eval.py refuses to run otherwise).
FROZEN_SHA256 = "b531768c707e416669228f4d2440502d731d885b27f67d9c4b4a407166d6d024"

_SAMPLE_INFO = PRInfo(title="Sample PR", author="someone", head_sha="0" * 40, base_ref="main",
                      url="https://github.com/o/r/pull/1", ci_status="failure")
_SAMPLE_FINDING = Finding(file="pkg/a.py", line=3, category="security", severity="medium", message="m",
                          evidence="x = 1", source="bandit", rule_id="B608")


def frozen_material() -> dict[str, Any]:
    """Everything that goes into the fingerprint, as plain JSON data."""
    sample_state = {"pr_info": _SAMPLE_INFO, "changed_lines": {"pkg/a.py": [1, 2, 3, 7]},
                    "static_findings": [_SAMPLE_FINDING]}
    return {
        "investigate_system": INVESTIGATE_SYSTEM,
        "report_findings_tool": REPORT_FINDINGS_TOOL,
        "analysis_tools": investigate.ANALYSIS_TOOLS,
        "nudge": investigate.NUDGE,
        "last_round": investigate.LAST_ROUND,
        "judge_system": JUDGE_SYSTEM,
        "judge_tool": JUDGE_TOOL,
        "sample_investigate_message": investigate_user_message(
            sample_state, changed_code={"pkg/a.py": number_lines(1, "def f():\n    return 1\n")},
            code_not_shown=["pkg/b.py:10-20 g"]),
        "sample_judge_message": judge_user_message(
            [{"id": 0, "file": "pkg/a.py", "line": 3, "category": "bug", "severity": "low", "message": "m",
              "evidence": "x = 1", "code": number_lines(1, "a\nb\nx = 1"), "has_tests": False}]),
        "limits": {
            "max_changed_code_lines": investigate.MAX_CHANGED_CODE_LINES,
            "max_read_lines": investigate.MAX_READ_LINES,
            "max_tool_result_chars": investigate.MAX_TOOL_RESULT_CHARS,
            "max_list_items": investigate.MAX_LIST_ITEMS,
            "judge_context": validate.JUDGE_CONTEXT,
            "default_max_agent_rounds": Settings.model_fields["max_agent_rounds"].default,
            "temperature": TEMPERATURE,
        },
        "default_models": {name: provider.default_model for name, provider in sorted(PROVIDERS.items())},
    }


def prompt_fingerprint() -> str:
    canonical = json.dumps(frozen_material(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


if __name__ == "__main__":
    print(prompt_fingerprint())
