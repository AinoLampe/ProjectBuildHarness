"""PBH-45: the reviewer learns how the user resolved an escalation, and what
the user closes stays closed."""

import asyncio
from pathlib import Path

import pytest

from harness.core.clock import FrozenClock
from harness.core.errors import EscalationRequired
from harness.folder import ProjectFolder
from harness.journal import (
    EscalationRecord,
    choose_proposal,
    latest_escalation_for,
    read_progress,
    read_rounds,
    record_escalation,
    resolve_escalation,
)
from harness.sandbox import CommandResult
from harness.stages.implement import ImplementStage
from harness.stages.review import ObjectiveResult, run_epic_review
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_reviewer import ScriptedReviewer, finding
from tests.fakes.scripts import FIXED, coding, result_of
from tests.fakes.stages import make_dialogue_stage as make_stage
from tests.fakes.stages import make_stage_from

_AGAIN = result_of(finding("F-001", "major", "no auth"))
_ACTIONS = {
    "accept_argument": 1,
    "waive": 2,
    "split_ticket": 3,
    "change_approach": 4,
    "amend_criteria": 5,
}


def _escalated(tmp_path: Path) -> tuple[ImplementStage, ProjectFolder]:
    stage, folder = make_stage(tmp_path, ScriptedReviewer([_AGAIN]), max_rounds=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(ScriptedRun(agent_ok("t"))), "")
    return stage, folder


def _t010(agent: FakeCodingAgent) -> list[str]:
    return [prompt for _dir, prompt in agent.calls if "implementing ticket T-010" in prompt]


@pytest.mark.parametrize("action", ["accept_argument", "waive"])
def test_closing_the_only_blocker_finishes_without_another_round(
    tmp_path: Path, action: str
) -> None:
    stage, folder = _escalated(tmp_path)
    choose_proposal(folder, "T-010", _ACTIONS[action], FrozenClock(FIXED).now())
    reviewer = ScriptedReviewer([])
    stage, _ = make_stage_from(folder, reviewer, stage)
    agent = coding()

    stage.run(folder, agent, "")

    assert _t010(agent) == []
    assert "T-010" not in reviewer.tickets
    assert "T-010" in {e.ticket for e in read_progress(folder)}
    [record] = read_rounds(folder, "T-010")
    assert [(f.id, f.status) for f in record.findings.findings] == [("F-001", "declined_accepted")]
    assert "closed by the user" in record.findings.findings[0].note
    assert "Closed by the user:" in folder.journal_escalations_md.read_text("utf-8")


@pytest.mark.parametrize("action", ["split_ticket", "change_approach", "amend_criteria", "other"])
def test_other_decisions_instruct_implementer_and_reviewer(tmp_path: Path, action: str) -> None:
    stage, folder = _escalated(tmp_path)
    now = FrozenClock(FIXED).now()
    if action == "other":
        resolve_escalation(folder, "T-010", "use tokens", now)
    else:
        choose_proposal(folder, "T-010", _ACTIONS[action], now)
    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.resolution is not None
    assert escalation.closed == []
    reviewer = ScriptedReviewer([])
    stage, _ = make_stage_from(folder, reviewer, stage)
    agent = coding(ScriptedRun(agent_ok("again")))

    stage.run(folder, agent, "")

    assert escalation.resolution in _t010(agent)[0]
    prompt = reviewer.prompts[reviewer.tickets.index("T-010")]
    assert "Decision of the user (binding)" in prompt
    assert escalation.resolution in prompt


def test_a_closed_finding_raised_again_does_not_escalate_again(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path)
    choose_proposal(folder, "T-010", _ACTIONS["waive"], FrozenClock(FIXED).now())
    reviewer = ScriptedReviewer([_AGAIN])
    stage, _ = make_stage_from(folder, reviewer, stage)
    # the checks are red when the decision is applied, green in the round after
    calls: list[int] = []
    run = stage.sandbox.run

    def _once_red(command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        result = run(command)
        if command[0] == "pytest" and not calls:
            calls.append(1)
            return CommandResult(exit_code=1, stdout="boom", stderr="")
        return result

    stage.sandbox.run = _once_red  # type: ignore[method-assign]
    agent = coding(ScriptedRun(agent_ok("again")))

    stage.run(folder, agent, "")

    # a failed check cannot be waived: the unit had to be implemented again
    assert len(_t010(agent)) == 1
    [record] = read_rounds(folder, "T-010")
    assert record.findings.verdict == "pass"
    assert record.findings.unresolved() == []


@pytest.mark.parametrize("mode", ["close", "acceptance-test"])
def test_the_epic_reviewer_gets_the_decision(tmp_path: Path, mode: str) -> None:
    reviewer = ScriptedReviewer([])
    green = ObjectiveResult(
        tests_passed=True, lint_passed=True, format_passed=True, types_passed=True, output="ok"
    )

    asyncio.run(
        run_epic_review(
            mode=mode,
            unit_id=f"E01::{mode}",
            epic_text="x",
            unit_context="",
            changed_paths=[],
            objective=green,
            adapter=reviewer,
            decision="use tokens",
        )
    )

    assert "Decision of the user (binding)\nuse tokens" in reviewer.prompts[0]


def test_a_failed_check_cannot_be_waived(tmp_path: Path) -> None:
    stage, folder = make_stage(tmp_path, ScriptedReviewer([]), max_rounds=1, red_pytest_runs=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(ScriptedRun(agent_ok("t"))), "")

    choose_proposal(folder, "T-010", _ACTIONS["waive"], FrozenClock(FIXED).now())

    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.chosen is not None
    assert "F-OBJ-1" in escalation.chosen.finding_ids
    assert escalation.closed == []


def test_closures_survive_a_later_escalation(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path)
    choose_proposal(folder, "T-010", _ACTIONS["waive"], FrozenClock(FIXED).now())
    stage, _ = make_stage_from(folder, ScriptedReviewer([]), stage)
    previous = latest_escalation_for(folder, "T-010")
    assert previous is not None

    record_escalation(
        folder,
        EscalationRecord(
            timestamp=FrozenClock(FIXED).now(),
            kind="ambiguity",
            ticket="T-010",
            context="which?",
            basis=previous.basis,
        ),
    )

    later = latest_escalation_for(folder, "T-010")
    assert later is not None and [f.id for f in later.closed] == ["F-001"]


def test_a_decision_does_not_finish_an_edited_ticket(tmp_path: Path) -> None:
    stage, folder = _escalated(tmp_path)
    choose_proposal(folder, "T-010", _ACTIONS["waive"], FrozenClock(FIXED).now())
    ticket = next(folder.spec_tickets_dir.glob("010-*.md"))
    ticket.write_text(ticket.read_text("utf-8") + "\nAlso log it.\n", encoding="utf-8")
    stage, _ = make_stage_from(folder, ScriptedReviewer([]), stage)
    agent = coding(ScriptedRun(agent_ok("again")))

    stage.run(folder, agent, "")

    assert len(_t010(agent)) == 1
