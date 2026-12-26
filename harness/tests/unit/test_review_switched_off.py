"""PBH-74: switching off the LLM review does not drop open findings."""

from dataclasses import replace
from pathlib import Path

import pytest

from harness.adapters.coding import AgentResult
from harness.contracts import Severity
from harness.core.errors import EscalationRequired
from harness.journal import (
    choose_proposal,
    open_escalations,
    read_rounds,
    resolve_escalation,
)
from harness.sandbox import Sandbox
from harness.stages.implement import ImplementStage
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_parallel import ParallelAgent, UnitReviewer
from tests.fakes.fake_reviewer import finding
from tests.unit.test_parallel import make_project
from tests.unit.test_parallel import make_stage as make_stage_parallel
from tests.unit.test_review_dialogue import (
    FIXED,
    ScriptedReviewer,
    coding,
    make_stage,
    result_of,
)


def _interrupted(tmp_path: Path, severity: Severity = "major") -> ImplementStage:
    """One round with an open finding, then the run stops in round 2."""
    reviewer = ScriptedReviewer(
        [result_of(finding("F-001", severity, "leaks-marker"), verdict="changes_requested")]
    )
    stage, _folder = make_stage(tmp_path, reviewer)
    crashing = FakeCodingAgent([ScriptedRun(agent_ok("r1")), RuntimeError("crash in round 2")])
    with pytest.raises(Exception, match="crash in round 2"):
        stage.run(stage.folder, crashing, "")
    return replace(stage, require_llm_review=False, reviewer=ScriptedReviewer([]))


def test_open_findings_stop_the_unit_until_the_user_closes_them(tmp_path: Path) -> None:
    stage = _interrupted(tmp_path)
    folder = stage.folder
    agent = coding()

    with pytest.raises(EscalationRequired, match="require_llm_review"):
        stage.run(folder, agent, "")

    assert agent.calls == []  # nothing nobody could verify is paid for
    [escalation] = open_escalations(folder)
    assert [f.id for f in escalation.ledger] == ["F-001"]
    assert "require_llm_review: true" in escalation.context
    assert {p.action for p in escalation.proposals} == {"accept_argument", "waive"}

    choose_proposal(folder, "T-010", 2, FIXED)
    stage.run(folder, coding(), "")

    [record] = read_rounds(folder, "T-010")
    assert record.findings.verdict == "pass"
    assert [(f.id, f.status) for f in record.findings.findings] == [("F-001", "declined_accepted")]


def test_an_answer_that_closes_nothing_leaves_the_findings_open(tmp_path: Path) -> None:
    stage = _interrupted(tmp_path)
    folder = stage.folder
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")
    resolve_escalation(folder, "T-010", "try harder", FIXED)
    agent = coding()

    with pytest.raises(EscalationRequired, match="require_llm_review"):
        stage.run(folder, agent, "")

    assert agent.calls == []
    assert [f.id for f in open_escalations(folder)[0].ledger] == ["F-001"]


def test_switching_the_review_on_again_reviews_the_unit(tmp_path: Path) -> None:
    stage = _interrupted(tmp_path)
    folder = stage.folder
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(), "")
    resolve_escalation(folder, "T-010", "review is on again", FIXED)
    reviewer = ScriptedReviewer([])

    replace(stage, require_llm_review=True, reviewer=reviewer).run(folder, coding(), "")

    assert reviewer.prompts
    assert open_escalations(folder) == []


def test_a_unit_without_open_findings_passes_as_before(tmp_path: Path) -> None:
    stage, folder = make_stage(tmp_path, ScriptedReviewer([]))
    stage = replace(stage, require_llm_review=False)

    stage.run(folder, coding(), "")

    assert open_escalations(folder) == []
    assert read_rounds(folder, "T-010")[-1].findings.verdict == "pass"


def test_open_findings_that_do_not_block_stay_in_the_ledger(tmp_path: Path) -> None:
    stage = _interrupted(tmp_path, "minor")
    folder = stage.folder

    stage.run(folder, coding(), "")

    assert open_escalations(folder) == []
    last = read_rounds(folder, "T-010")[-1].findings
    assert last.verdict == "pass"
    assert [(f.id, f.status) for f in last.findings] == [("F-001", "open")]


def test_a_parallel_run_keeps_the_findings_of_an_interrupted_unit(tmp_path: Path) -> None:
    project, version = make_project(tmp_path, {10: []})

    class CrashesInRoundTwo(ParallelAgent):
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            if self.calls:
                raise RuntimeError("crash in round 2")
            return super().run(workdir, prompt, sandbox)

    interrupted = make_stage_parallel(project, version, reviewer=UnitReviewer({"T-010"}), rounds=3)
    with pytest.raises(RuntimeError, match="crash in round 2"):
        interrupted.run(project, CrashesInRoundTwo({}), "")

    agent = ParallelAgent({})
    result = replace(interrupted, require_llm_review=False).run(project, agent, "")

    assert agent.calls == []
    [escalation] = open_escalations(project)
    assert escalation.ledger and "require_llm_review" in escalation.context
    assert any("require_llm_review" in question for question in result.blocking_questions)
