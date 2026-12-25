"""PBH-44: differences found by the final check stay until they are answered."""

from pathlib import Path

from typer.testing import CliRunner

from harness.adapters.claude_code import ReviewResult
from harness.adapters.coding import TokenUsage
from harness.adapters.text import GenerationResult
from harness.cli import app
from harness.contracts import Finding, ReviewFindings
from harness.drift import decision_section, drift_proposals, latest_drift
from harness.folder import ProjectFolder
from harness.journal import (
    EscalationRecord,
    choose_proposal,
    open_escalations,
    read_progress,
    record_escalation,
    resolve_escalation,
)
from harness.orchestrator import Orchestrator
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import ticket_json, tickets_result
from tests.test_e2e_parallel import build, clean_files
from tests.test_e2e_pipeline import CONFIG_YAML, FIXED


class Reviewer:
    """Passes every unit; the final check reports a missing page."""

    def __init__(self, missing: bool = True) -> None:
        self.missing = missing
        self.final_prompts: list[str] = []
        self.units: list[str] = []

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        self.units.append(ticket)
        findings: list[Finding] = []
        if ticket == "__final_acceptance__":
            self.final_prompts.append(prompt)
            if self.missing:
                findings = [
                    Finding(id="F-001", severity="major", location="R-001", description="no page")
                ]
        verdict = "changes_requested" if findings else "pass"
        return ReviewResult(
            findings=ReviewFindings(verdict=verdict, findings=findings), usage=TokenUsage(0, 0)
        )


def _run(
    tmp_path: Path, reviewer: Reviewer, *, tickets: bool = False
) -> tuple[Orchestrator, ProjectFolder, ParallelAgent]:
    agent = ParallelAgent({})
    orchestrator, folder = build(tmp_path, CONFIG_YAML, agent)
    orchestrator.reviewer_adapter = reviewer
    script: list[GenerationResult | Exception] = []
    if tickets:
        script.append(tickets_result(ticket_json("030", "page", epic="E02")))
    text = FakeTextAdapter(script=script)
    orchestrator.concept_adapter = orchestrator.guidelines_adapter = text
    orchestrator.tickets_adapter = text
    return orchestrator, folder, agent


def _first_run(tmp_path: Path) -> ProjectFolder:
    orchestrator, folder = build(tmp_path, CONFIG_YAML, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = Reviewer()
    result = orchestrator.run()
    assert not result.halted and "no page" in result.warnings[0]
    return folder


def test_every_run_shows_an_open_difference_and_creates_nothing(tmp_path: Path) -> None:
    folder = _first_run(tmp_path)

    for _attempt in range(2):
        reviewer = Reviewer()
        orchestrator, folder, agent = _run(tmp_path, reviewer)
        result = orchestrator.run()
        assert "no page" in result.warnings[0]
        assert reviewer.units == [] and agent.calls == []

    assert [p.name[:3] for p in folder.spec_tickets_epics_dir.glob("E*.md")] == ["E01"]
    cli = CliRunner().invoke(app, ["status", "--project", str(folder.root)])
    assert "Create additional tickets" in cli.stdout


def test_confirmed_tickets_are_implemented_and_the_check_repeated(tmp_path: Path) -> None:
    folder = _first_run(tmp_path)
    choose_proposal(folder, None, 1, FIXED)

    reviewer = Reviewer(missing=False)
    orchestrator, folder, agent = _run(tmp_path, reviewer, tickets=True)
    result = orchestrator.run()

    assert result.warnings == []
    assert [unit for _kind, unit, _dir, _prompt in agent.calls] == ["T-030"]
    assert reviewer.units == ["T-030", "E02::close", "__final_acceptance__"]
    done = {e.ticket for e in read_progress(folder)}
    assert {"T-010", "T-030", "E02::close", "__final_acceptance__"} <= done
    assert open_escalations(folder) == []

    reviewer = Reviewer()
    orchestrator, folder, agent = _run(tmp_path, reviewer)
    assert orchestrator.run().warnings == [] and reviewer.units == []


def test_an_accepted_difference_is_not_reported_again(tmp_path: Path) -> None:
    folder = _first_run(tmp_path)
    choose_proposal(folder, None, 2, FIXED)

    reviewer = Reviewer()  # still finds it
    orchestrator, folder, agent = _run(tmp_path, reviewer)
    result = orchestrator.run()

    assert result.warnings == [] and agent.calls == []
    assert reviewer.units == ["__final_acceptance__"]
    assert "Accepted differences" in reviewer.final_prompts[0]
    assert "no page" in reviewer.final_prompts[0]


def test_a_written_answer_reaches_the_repeated_check(tmp_path: Path) -> None:
    folder = _first_run(tmp_path)
    resolve_escalation(folder, None, "R-001 is fine as it is", FIXED)

    reviewer = Reviewer(missing=False)
    orchestrator, folder, _agent = _run(tmp_path, reviewer)

    assert orchestrator.run().warnings == []
    assert "R-001 is fine as it is" in reviewer.final_prompts[0]


def test_earlier_answers_survive_later_differences(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)

    def _report(location: str, description: str) -> None:
        finding = Finding(id="F-001", severity="major", location=location, description=description)
        record_escalation(
            folder,
            EscalationRecord(
                timestamp=FIXED,
                kind="drift",
                ticket=None,
                context=description,
                ledger=[finding],
                proposals=drift_proposals([finding]),
            ),
        )

    _report("R-001", "no page")
    choose_proposal(folder, None, 2, FIXED)
    _report("R-002", "no export")
    choose_proposal(folder, None, 2, FIXED)
    _report("R-003", "no import")
    resolve_escalation(folder, None, "imports can wait", FIXED)
    _report("R-004", "no log")

    record = latest_drift(folder)
    assert record is not None
    assert [f.location for f in record.closed] == ["R-001", "R-002"]
    section = decision_section(record)
    assert "R-001" in section and "R-002" in section and "imports can wait" in section


def test_a_report_without_findings_offers_no_tickets() -> None:
    assert [p.action for p in drift_proposals([])] == ["waive"]
