"""PBH-75: an answer recorded before escalations carried a build number is
not applied; the question is asked again."""

import contextlib
from dataclasses import replace
from pathlib import Path

import pytest

from harness.core.errors import EscalationRequired
from harness.folder import ProjectFolder
from harness.journal import (
    EscalationRecord,
    choose_proposal,
    latest_escalation_for,
    open_escalations,
    read_escalations,
    record_escalation,
)
from harness.stages.implement import ImplementStage
from tests.fakes.fake_reviewer import ScriptedReviewer, finding
from tests.fakes.scripts import FIXED, coding, result_of
from tests.fakes.stages import make_dialogue_stage as make_stage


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


def test_an_old_open_escalation_gets_the_warning_once(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path, choose=None)

    for _ in range(2):
        with pytest.raises(EscalationRequired):
            stage.run(folder, coding(), "")

    assert len(read_escalations(folder)) == 2
    [escalation] = open_escalations(folder)
    assert "no longer applies" in escalation.context


def test_the_new_answer_is_tied_to_the_present_ticket_text(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path, choose=2)

    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")

    assert open_escalations(folder)[0].basis is not None


@pytest.mark.parametrize(
    ("ticket", "kind", "resolution"),
    [
        ("T-010::merge", "review_exhausted", "superseded: merged"),
        (None, "drift", "leave it"),
    ],
    ids=["superseded-merge", "unapplied-drift"],
)
def test_old_records_that_never_counted_are_left_alone(
    tmp_path: Path, ticket: str | None, kind: str, resolution: str
) -> None:
    stage, folder = make_stage(tmp_path, ScriptedReviewer([]))
    record_escalation(
        folder,
        EscalationRecord(
            timestamp=FIXED, kind=kind, ticket=ticket, context="c", resolution=resolution
        ),
    )
    _old_journal(folder)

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


def test_accepted_differences_from_before_are_asked_again(tmp_path: Path) -> None:
    stage, folder = make_stage(tmp_path, ScriptedReviewer([]))
    record_escalation(
        folder,
        EscalationRecord(
            timestamp=FIXED,
            kind="drift",
            ticket=None,
            context="c",
            resolution="leave it",
            closed=[finding("F-001", "major", "no export", status="declined_accepted")],
        ),
    )
    _old_journal(folder)

    with contextlib.suppress(EscalationRequired):
        stage.run(folder, coding(), "")

    asked = read_escalations(folder)[1]
    assert asked.kind == "drift" and asked.resolution is None and asked.closed == []
