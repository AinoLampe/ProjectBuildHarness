"""PBH-75: an answer recorded before escalations carried a build number is
not applied; the question is asked again."""

from dataclasses import replace
from pathlib import Path

import pytest

from harness.core.errors import EscalationRequired
from harness.folder import ProjectFolder
from harness.journal import (
    choose_proposal,
    latest_escalation_for,
    open_escalations,
    read_escalations,
)
from harness.stages.implement import ImplementStage
from tests.fakes.fake_reviewer import finding
from tests.unit.test_review_dialogue import (
    FIXED,
    ScriptedReviewer,
    coding,
    make_stage,
    result_of,
)


def _old_journal(folder: ProjectFolder) -> None:
    """Strip the build numbers, as a journal from before PBH-46 has none."""
    records = [
        record.model_dump(mode="json", exclude={"build", "basis"})
        for record in read_escalations(folder)
    ]
    folder.write_json_atomic(folder.journal_escalations_json, records)


def _escalated(tmp_path: Path, choose: int | None) -> tuple[ImplementStage, ProjectFolder]:
    reviewer = ScriptedReviewer([result_of(finding("F-001", "major", "leaks-marker"))])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")
    if choose is not None:
        choose_proposal(folder, "T-010", choose, FIXED)
    _old_journal(folder)
    return replace(stage, reviewer=ScriptedReviewer([])), folder


def test_an_old_answer_is_asked_again_instead_of_applied(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path, choose=2)
    assert len(read_escalations(folder)) == 2  # it still loads
    agent = coding()

    with pytest.raises(EscalationRequired):
        stage.run(folder, agent, "")

    assert agent.calls == []
    [escalation] = open_escalations(folder)
    assert escalation.ticket == "T-010"
    assert [f.id for f in escalation.ledger] == ["F-001"]
    assert escalation.proposals
    assert escalation.closed == []
    assert "harness resolve" in escalation.context


def test_the_new_answer_applies(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path, choose=2)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")
    choose_proposal(folder, "T-010", 2, FIXED)

    stage.run(folder, coding(), "")

    assert open_escalations(folder) == []
    answered = latest_escalation_for(folder, "T-010")
    assert answered is not None and [f.id for f in answered.closed] == ["F-001"]


def test_an_old_open_escalation_stays_as_it_is(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path, choose=None)

    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")

    assert len(read_escalations(folder)) == 1


def test_an_old_answer_for_a_finished_ticket_is_left_alone(tmp_path: Path) -> None:
    reviewer = ScriptedReviewer([result_of(finding("F-001", "major", "x"))])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")
    choose_proposal(folder, "T-010", 2, FIXED)
    replace(stage, reviewer=ScriptedReviewer([])).run(folder, coding(), "")
    _old_journal(folder)
    count = len(read_escalations(folder))

    replace(stage, reviewer=ScriptedReviewer([])).run(folder, coding(), "")

    assert len(read_escalations(folder)) == count
    assert open_escalations(folder) == []
