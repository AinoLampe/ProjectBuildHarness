"""PBH-60: a project built in two phases, from start to end."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.claude_code import ReviewResult
from harness.adapters.coding import AgentResult
from harness.cli import app
from harness.contracts import Finding, ReviewFindings
from harness.folder import ProjectFolder
from harness.orchestrator import Orchestrator
from harness.sandbox import Sandbox
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_reviewer import DriftReviewer as Reviewer
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import epic_json, plan_result, ticket_json, tickets_result
from tests.fakes.pipeline import build
from tests.fakes.scripts import PHASED_CONCEPT, clean_files, text_script


def _build(
    tmp_path: Path, acceptance: bool, reviewer: Reviewer
) -> tuple[Orchestrator, ProjectFolder, ParallelAgent]:
    """E01 is split over both phases, E02 belongs to phase 2."""
    config = CONFIG_YAML + "  phasing: concept_decides\n"
    if acceptance:
        config = config.replace("acceptance_tests: false", "acceptance_tests: true")
    agent = ParallelAgent(clean_files())
    orchestrator, folder = build(tmp_path, config, agent)
    text = FakeTextAdapter(
        script=[
            *text_script(PHASED_CONCEPT)[:-2],
            plan_result(
                epic_json(),
                epic_json("E02", "export", depends_on=["E01"], requirement_ids=["R-002"]),
            ),
            tickets_result(
                ticket_json("010", "alpha", phase="phase-1"),
                ticket_json("020", "beta", phase="phase-2"),
            ),
            tickets_result(ticket_json("030", "export", epic="E02", phase="phase-2")),
        ]
    )
    orchestrator.concept_adapter = orchestrator.guidelines_adapter = text
    orchestrator.tickets_adapter = text
    orchestrator.reviewer_adapter = reviewer
    return orchestrator, folder, agent


def test_both_phases_are_checked_and_the_last_one_finishes(tmp_path: Path) -> None:
    reviewer = Reviewer(missing=False)
    orchestrator, folder, agent = _build(tmp_path, False, reviewer)

    first = orchestrator.run()

    assert first.halt_reason == "phase_boundary"
    assert reviewer.units == ["T-010", "E01::close", "__final_acceptance__"]
    assert "020-beta (phase phase-2" in reviewer.final_prompts[0]

    moved = CliRunner().invoke(app, ["phase", "--project", str(folder.root), "--next"])
    assert moved.exit_code == 0, moved.output
    reviewer.units.clear()
    second = orchestrator.run()

    assert not second.halted and second.warnings == []
    assert reviewer.units == [
        "T-020",
        "E01::close",
        "T-030",
        "E02::close",
        "__final_acceptance__",
    ]
    assert "Not part of the current phase" not in reviewer.final_prompts[-1]
    assert [unit for _kind, unit, _dir, _prompt in agent.calls] == ["T-010", "T-020", "T-030"]


class _FirstPrompt(Exception):
    pass


def test_acceptance_tests_leave_out_what_a_later_phase_delivers(tmp_path: Path) -> None:
    orchestrator, _folder, _agent = _build(tmp_path, True, Reviewer(missing=False))
    prompts: list[str] = []

    class Recorder(ParallelAgent):
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            prompts.append(prompt)
            raise _FirstPrompt

    orchestrator.coding_adapter = Recorder({})

    with pytest.raises(_FirstPrompt):
        orchestrator.run()

    # E01 comes first; E02 has no ticket in this phase and is left out
    assert "acceptance tests of epic E01" in prompts[0]
    assert "## Not part of the current phase" in prompts[0] and "- 020-beta" in prompts[0]


def test_requirements_of_later_phases_are_not_reported(tmp_path: Path) -> None:
    class LaterMissing(Reviewer):
        def review(
            self,
            ticket: str,
            diff_paths: list[Path],
            criteria: str,
            objective_results: str,
            prompt: str,
        ) -> ReviewResult:
            result = super().review(ticket, diff_paths, criteria, objective_results, prompt)
            if ticket != "__final_acceptance__":
                return result
            finding = Finding(id="F-001", severity="major", location="R-002", description="none")
            findings = ReviewFindings(verdict="changes_requested", findings=[finding])
            return ReviewResult(findings=findings, usage=result.usage)

    reviewer = LaterMissing(missing=False)
    orchestrator, _folder, _agent = _build(tmp_path, False, reviewer)

    assert orchestrator.run().warnings == []
