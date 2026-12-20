"""T-550: every shipped template's placeholders must exactly match the
variables the corresponding stage actually supplies at render time — this
catches drift in either direction (an unused variable in the code, or a
placeholder the code never supplies, which would raise `PromptError` at
run time against a real model)."""

import pytest

from harness.prompts import DEFAULT_TEMPLATE_DIR, DEFAULT_TEMPLATE_VERSION, extract_placeholders

# One entry per named template: the exact variable set its stage passes to
# `render_prompt`/`self._render` today. Update this alongside any stage
# change that adds/removes a variable.
EXPECTED_VARIABLES: dict[str, set[str]] = {
    "brainstorm": {
        "requirements",
        "flagged_ambiguities",
        "instructions",
        "qa_transcript",
        "project_state",
        "draft_concept",
    },
    "concept_write": {
        "requirements",
        "original_requirements",
        "resolved_questions",
        "project_state",
        "phasing_instruction",
    },
    "concept_self_review": {"concept", "qa_transcript", "project_state"},
    "concept_readiness": {"concept", "phasing_instruction"},
    "survey_summarise": {"inventory", "requirements"},
    "concept_revise": {"concept", "resolutions", "draft_note"},
    "guidelines": {"concept", "project_state"},
    "guidelines_consolidation": {"concept", "guidelines"},
    "epic_plan": {"concept", "guidelines", "phasing", "project_state", "requirements"},
    "requirements_normalise": {"requirements", "instructions", "draft_concept"},
    "epic_tickets": {
        "concept",
        "guidelines",
        "project_state",
        "overview",
        "epic_id",
        "epic_file",
        "earlier_tickets",
        "next_ticket_number",
    },
    "implement_bootstrap": {
        "ticket_id",
        "ticket_text",
        "frozen_concept_path",
        "frozen_guidelines_path",
        "overview_path",
        "epic_file_path",
        "pending_acceptance_dir",
    },
    "review_gate": {
        "ticket_text",
        "acceptance_criteria",
        "changed_files",
        "objective_results",
        "concept_path",
        "guidelines_path",
        "round_number",
        "prior_findings",
        "resolution_report",
        "blocking_severities",
    },
    "review_proposals": {"ticket_text", "ledger", "last_report"},
    "final_acceptance": {"requirements", "requirement_checklist", "frozen_concept", "epics"},
    "implement_round": {
        "ticket_id",
        "ticket_text",
        "frozen_concept_path",
        "frozen_guidelines_path",
        "ledger",
        "max_rounds",
        "previous_report",
        "round_number",
        "epic_file_path",
        "pending_acceptance_dir",
    },
    "epic_acceptance_test_write": {
        "epic_id",
        "epic_text",
        "pending_dir",
        "project_state_path",
        "overview_path",
        "frozen_concept_path",
        "frozen_guidelines_path",
    },
    "epic_close": {
        "epic_id",
        "epic_text",
        "e2e_dir",
        "failing_output",
        "ledger",
        "frozen_concept_path",
        "frozen_guidelines_path",
    },
    "merge_resolve": {
        "ticket_id",
        "ticket_text",
        "conflicted_files",
        "integration_summary",
        "frozen_concept_path",
        "frozen_guidelines_path",
    },
    "epic_review": {
        "mode",
        "epic_text",
        "unit_context",
        "changed_files",
        "objective_results",
        "concept_path",
        "guidelines_path",
        "round_number",
        "prior_findings",
        "resolution_report",
        "blocking_severities",
    },
}


def test_every_named_template_has_an_expected_variable_entry() -> None:
    from harness.prompts import NAMED_TEMPLATES

    assert set(NAMED_TEMPLATES) == set(EXPECTED_VARIABLES)


@pytest.mark.parametrize("name", sorted(EXPECTED_VARIABLES))
def test_template_placeholders_exactly_match_supplied_variables(name: str) -> None:
    path = DEFAULT_TEMPLATE_DIR / DEFAULT_TEMPLATE_VERSION / f"{name}.md"
    placeholders = extract_placeholders(path.read_text(encoding="utf-8"))
    assert placeholders == EXPECTED_VARIABLES[name], (
        f"{name}.md placeholders {placeholders} != supplied variables {EXPECTED_VARIABLES[name]}"
    )


def test_no_shipped_template_contains_the_first_draft_placeholder_marker() -> None:
    template_dir = DEFAULT_TEMPLATE_DIR / DEFAULT_TEMPLATE_VERSION
    offenders = [
        path.name
        for path in template_dir.glob("*.md")
        if "FIRST-DRAFT PLACEHOLDER" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
