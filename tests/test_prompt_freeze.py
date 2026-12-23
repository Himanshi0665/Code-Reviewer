"""7.1: the prompts are frozen for the Phase 7 evaluation.

FROZEN_SHA256 was recorded on 2026-12-23, before the held-out eval PRs (#4-#15) were created. If this test fails,
something the LLM sees has changed. Do not update the hash during Phase 7: changing prompts after seeing eval
results would tune them on the held-out set (PROGRESS.md, Phase 7 MUST).
"""

from evals.prompt_freeze import FROZEN_SHA256, frozen_material, prompt_fingerprint
from reviewer.prompts import INVESTIGATE_SYSTEM

RECORDED = "b531768c707e416669228f4d2440502d731d885b27f67d9c4b4a407166d6d024"  # also written here, so moving it is visible


def test_the_frozen_hash_is_the_one_recorded_before_the_held_out_prs():
    assert FROZEN_SHA256 == RECORDED


def test_prompts_are_frozen():
    assert prompt_fingerprint() == FROZEN_SHA256


def test_the_fingerprint_covers_the_prompt_tools_builders_limits_and_models():
    material = frozen_material()

    assert set(material) == {"investigate_system", "report_findings_tool", "analysis_tools", "nudge", "last_round",
                             "judge_system", "judge_tool", "sample_investigate_message", "sample_judge_message",
                             "limits", "default_models"}
    assert material["investigate_system"] == INVESTIGATE_SYSTEM
    assert {"groq", "gemini"} == set(material["default_models"])


def test_a_one_character_change_changes_the_fingerprint(monkeypatch):
    import evals.prompt_freeze as freeze

    monkeypatch.setattr(freeze, "INVESTIGATE_SYSTEM", INVESTIGATE_SYSTEM + " ")

    assert freeze.prompt_fingerprint() != FROZEN_SHA256
