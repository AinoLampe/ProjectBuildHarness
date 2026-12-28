"""Structured concept readiness (T-720): the model's `ReadinessSelfCheck`
replaces keyword sniffing; a gap re-enters the bounded interview."""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

import harness.stages.concept as concept_module
from harness.adapters.text import GenerationResult, TokenUsage
from harness.contracts import InterviewAnswers, InterviewRound, ReadinessSelfCheck
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.journal import read_decisions
from harness.stages.concept import ConceptStage
from tests.fakes.fake_interview import (
    ALL_READY_JSON,
    NO_BLOCKING_JSON,
    WITH_BLOCKING_JSON,
    readiness_json,
    recording_answers,
)
from tests.fakes.fake_text import FakeTextAdapter
from tests.unit.test_concept_stage import READY_CONCEPT_WITH_PHASING

NO_PHASING_CONCEPT = READY_CONCEPT_WITH_PHASING.replace(
    "```yaml\nphases:\n  - id: phase-1\n    name: MVP\n    scope: core\n    active: true\n"
    "stop_after_active_phase: true\n```",
    "No phasing is needed for this small project.",
)
# describes its parts without ever using the word "component"
PROSE_CONCEPT = (
    "# Concept\n\n## Parts\nAn auth module and a gateway module.\n\n## Entities\nUser.\n\n"
    "## Phasing\nNo phasing is needed.\n"
)
TECH_UNDECIDED = readiness_json(technology_stack=False)


def gen(text: str) -> GenerationResult:
    return GenerationResult(text=text, usage=TokenUsage(10, 10))


def stage_for(
    tmp_path: Path, ask: Callable[[InterviewRound], InterviewAnswers], *, max_rounds: int = 3
) -> tuple[ConceptStage, ProjectFolder]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    return (
        ConceptStage(
            folder=folder,
            max_rounds=max_rounds,
            ask_user=ask,
            phasing_policy="concept_decides",
        ),
        folder,
    )


def no_ask(_round: InterviewRound) -> InterviewAnswers:
    pytest.fail("the user must not be asked")


def test_no_keyword_table_remains_in_the_concept_stage() -> None:
    assert not hasattr(concept_module, "READINESS_CHECKLIST")
    assert not hasattr(concept_module, "missing_readiness_items")


def test_a_concept_without_the_word_component_passes_when_the_self_check_is_all_true(
    tmp_path: Path,
) -> None:
    stage, folder = stage_for(tmp_path, no_ask)
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(PROSE_CONCEPT),
            gen(NO_BLOCKING_JSON),
            gen(ALL_READY_JSON),
        ]
    )

    stage.run(folder, adapter, "")

    assert "component" not in PROSE_CONCEPT.lower()
    assert folder.spec_concept_md.read_text(encoding="utf-8") == PROSE_CONCEPT
    assert [t for t, _ in adapter.templates].count("concept_readiness") == 1


def test_an_undecided_stack_re_enters_the_interview_once_and_passes_after_revision(
    tmp_path: Path,
) -> None:
    asked: list[InterviewRound] = []
    stage, folder = stage_for(tmp_path, recording_answers(asked, "PostgreSQL and FastAPI"))
    revised = NO_PHASING_CONCEPT + "\n## Technology Stack\nPostgreSQL and FastAPI.\n"
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),  # brainstorm
            gen(NO_PHASING_CONCEPT + "\nTech stack to be decided.\n"),  # concept write
            gen(NO_BLOCKING_JSON),  # self-review
            gen(TECH_UNDECIDED),  # readiness 1: technology_stack false
            gen(NO_BLOCKING_JSON),  # the interview's next round: nothing further
            gen(revised),  # concept_revise
            gen(ALL_READY_JSON),  # readiness 2
        ]
    )

    stage.run(folder, adapter, "")

    assert len(asked) == 1  # exactly one more ask_user call
    assert [q.id for q in asked[0].blocking] == ["Q-READY-1"]
    assert asked[0].part == "readiness"
    assert "technology stack" in asked[0].blocking[0].text
    assert [t for t, _ in adapter.templates] == [
        "brainstorm",
        "concept_write",
        "concept_self_review",
        "concept_readiness",
        "concept_self_review",
        "concept_revise",
        "concept_readiness",
    ]
    revise_prompt = adapter.calls[5][0]
    assert "A: PostgreSQL and FastAPI" in revise_prompt
    assert "PostgreSQL and FastAPI." in folder.spec_concept_md.read_text(encoding="utf-8")


def test_the_readiness_derived_question_is_shown_in_open_questions_md(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path, recording_answers([], "Postgres"))
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(NO_PHASING_CONCEPT),
            gen(NO_BLOCKING_JSON),
            gen(TECH_UNDECIDED),
            gen(NO_BLOCKING_JSON),
            gen(NO_PHASING_CONCEPT),
            gen(ALL_READY_JSON),
        ]
    )

    stage.run(folder, adapter, "")

    text = folder.spec_open_questions_md.read_text(encoding="utf-8")
    assert "[Q-READY-1]" in text and "technology stack" in text
    assert "## Decisions needed (blocking)" in text


def test_still_missing_after_the_revision_raises_naming_the_items_with_two_readiness_calls(
    tmp_path: Path,
) -> None:
    stage, folder = stage_for(tmp_path, recording_answers([], "n/a"))
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(NO_PHASING_CONCEPT),
            gen(NO_BLOCKING_JSON),
            gen(TECH_UNDECIDED),
            gen(NO_BLOCKING_JSON),
            gen(NO_PHASING_CONCEPT),
            gen(readiness_json(technology_stack=False, data_model=False)),
        ]
    )

    with pytest.raises(StageError, match="technology stack") as excinfo:
        stage.run(folder, adapter, "")

    assert "data model" in str(excinfo.value)
    assert [t for t, _ in adapter.templates].count("concept_readiness") == 2  # never a third
    assert not folder.spec_concept_md.exists()


def test_the_interview_cap_is_shared_with_the_self_review_not_reset(tmp_path: Path) -> None:
    asked: list[InterviewRound] = []
    stage, folder = stage_for(tmp_path, recording_answers(asked, "ok"), max_rounds=1)
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),  # brainstorm
            gen(NO_PHASING_CONCEPT),  # concept write
            gen(WITH_BLOCKING_JSON),  # self-review round 1 (uses the only round)
            gen(NO_PHASING_CONCEPT),  # concept_revise
            gen(TECH_UNDECIDED),  # readiness: a gap, but no round is left
        ]
    )

    with pytest.raises(StageError, match="round cap"):
        stage.run(folder, adapter, "")

    assert len(asked) == 1  # the readiness gap got no extra round
    assert [t for t, _ in adapter.templates].count("concept_readiness") == 1


def test_readiness_unparseable_output_gets_one_bounded_re_ask(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path, no_ask)
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(NO_PHASING_CONCEPT),
            gen(NO_BLOCKING_JSON),
            gen("the concept looks fine to me"),
            gen(ALL_READY_JSON),
        ]
    )

    stage.run(folder, adapter, "")

    assert [t for t, _ in adapter.templates][-2:] == ["concept_readiness", "concept_readiness"]


def test_the_phasing_decision_item_is_judged_against_the_policy(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "# Project state")
    stage = ConceptStage(
        folder=folder,
        max_rounds=3,
        ask_user=no_ask,
        phasing_policy="single",  # type: ignore[arg-type]
    )
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(NO_PHASING_CONCEPT),
            gen(NO_BLOCKING_JSON),
            gen(ALL_READY_JSON),
        ]
    )

    stage.run(folder, adapter, "")

    readiness_prompt = adapter.calls[3][0]
    assert "Declare **no** phasing" in readiness_prompt  # the single-phase policy text
    assert read_decisions(folder) == []


def test_readiness_self_check_carries_evidence_and_reports_missing_items() -> None:
    check = ReadinessSelfCheck.model_validate(json.loads(readiness_json(data_model=False)))
    assert check.evidence == {"component_breakdown": "## Components"}
    assert check.missing_items() == ["data model / key entities"]
    assert (
        ReadinessSelfCheck.model_validate(
            {k: True for k in json.loads(ALL_READY_JSON) if k != "evidence"}
        ).evidence
        == {}
    )
