"""Orchestrator wiring of Stage 0 (T-610): gating, run-log, budget, freeze,
declared inputs of the three spec stages, and the `survey` CLI command."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import app
from harness.config import HarnessConfig
from harness.core.clock import Clock, FrozenClock
from harness.core.errors import FolderError
from harness.folder import ProjectFolder
from harness.freeze import freeze_spec, latest_version
from harness.gates import GateResponse
from harness.journal import latest_gate_outcome, read_run_log
from harness.stages.concept import ConceptStage
from harness.stages.guidelines import GuidelinesStage
from harness.stages.tickets import TicketsStage
from tests.fakes.configs import CONFIG_YAML, VALID_CONFIG
from tests.fakes.fake_inspector import FakeInspector, inspect_result
from tests.fakes.fake_interview import auto_answers
from tests.fakes.fake_orchestrator import StubOrchestrator
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.pipeline import setup_orchestrator

FIXED = datetime(2026, 1, 1, tzinfo=UTC)
INTERACTIVE_SURVEY = CONFIG_YAML.replace("gates:\n", "gates:\n  survey: interactive\n")


def test_greenfield_survey_is_never_gated_interactively(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = setup_orchestrator(
        tmp_path, config_text=INTERACTIVE_SURVEY
    )
    shown: list[str] = []
    orchestrator.gate_io = lambda artifact: (shown.append(artifact.text), GateResponse("approve"))[
        1
    ]

    orchestrator.run()

    assert shown == []  # gates.survey is interactive, but the survey is greenfield
    outcome = latest_gate_outcome(folder, "survey")
    assert outcome is not None and outcome.decision == "approve"


def test_existing_project_survey_is_gated_logged_and_costed(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    orchestrator, folder, _text, _coding = setup_orchestrator(
        tmp_path, config_text=INTERACTIVE_SURVEY
    )
    inspector = FakeInspector([inspect_result(cost_usd=0.25)])
    orchestrator.inspector_adapter = inspector
    shown: list[str] = []
    orchestrator.gate_io = lambda artifact: (shown.append(artifact.text), GateResponse("approve"))[
        1
    ]

    orchestrator.run()

    assert len(inspector.prompts) == 1
    assert len(shown) == 1 and "Layered Python service" in shown[0]
    survey_entries = [e for e in read_run_log(folder) if e.stage == "survey" and e.event is None]
    assert [(e.prompt_template, e.estimated_cost_usd) for e in survey_entries] == [
        ("survey_summarise", 0.25)
    ]
    assert orchestrator.budget_guard.total_spent_usd >= 0.25


def test_existing_project_without_an_inspector_fails_loudly(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    orchestrator, _folder, _text, _coding = setup_orchestrator(tmp_path)
    from harness.core.errors import StageError

    with pytest.raises(StageError, match="read-only agent"):
        orchestrator.run()


def test_every_spec_stage_receives_the_project_state(tmp_path: Path) -> None:
    orchestrator, folder, text_adapter, _coding = setup_orchestrator(tmp_path)
    orchestrator.run()

    marker = folder.read_text(folder.spec_project_state_md) or ""
    assert marker
    covered = {
        "brainstorm",
        "concept_write",
        "concept_self_review",
        "guidelines",
        "epic_plan",
        "epic_tickets",
    }
    seen: set[str] = set()
    for (prompt, files), (template, _version) in zip(
        text_adapter.calls, text_adapter.templates, strict=True
    ):
        if template in covered:
            seen.add(template)
            assert "project-state.md" in files, template
            assert marker in prompt, template
    assert seen == covered


def test_a_hand_edit_of_the_survey_refreezes_the_spec(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = setup_orchestrator(tmp_path)
    orchestrator.run()
    before = latest_version(folder)

    folder.write_text(folder.spec_project_state_md, "# Project state\n\nedited by hand")
    orchestrator.clock = FrozenClock(FIXED.replace(hour=5))
    # approves the edit (auto_approve in CONFIG)
    orchestrator._ensure_survey()  # pyright: ignore[reportPrivateUsage]
    after = orchestrator._ensure_frozen()  # pyright: ignore[reportPrivateUsage]

    assert after != before


@pytest.mark.parametrize("stage_name", ["concept", "guidelines", "tickets"])
def test_spec_stages_raise_folder_error_without_the_survey(tmp_path: Path, stage_name: str) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "req")
    folder.write_text(folder.spec_concept_md, "# c")
    folder.write_text(folder.spec_guidelines_md, "# g")
    folder.write_text(folder.spec_phasing_yaml, "phases: []\n")
    adapter = FakeTextAdapter(script=[GenerationResult("x", TokenUsage(1, 1))])
    with pytest.raises(FolderError):
        if stage_name == "concept":
            ConceptStage(folder=folder, max_rounds=1, ask_user=auto_answers).run(
                folder, adapter, ""
            )
        elif stage_name == "guidelines":
            GuidelinesStage(folder=folder, clock=FrozenClock(FIXED)).run(folder, adapter, "")
        else:
            frozen = freeze_spec(folder, FrozenClock(FIXED))  # no survey -> not frozen
            TicketsStage(
                folder=folder, frozen_version=frozen.version, clock=FrozenClock(FIXED)
            ).run(folder, adapter, "")


def test_survey_command_moves_the_previous_survey_aside_and_prints_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator, folder, _text, _coding = setup_orchestrator(tmp_path)
    orchestrator.run()
    old = folder.read_text(folder.spec_project_state_md)

    def fake_build(f: ProjectFolder, c: HarnessConfig, clock: Clock) -> StubOrchestrator:
        return orchestrator  # type: ignore[return-value]

    monkeypatch.setattr(cli_module, "build_orchestrator", fake_build)
    folder.write_text(folder.harness_config_yaml, VALID_CONFIG)

    result = CliRunner().invoke(app, ["survey", "--project", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "greenfield" in result.stdout
    moved = list(folder.spec_invalidated_dir.rglob("project-state.md"))
    assert len(moved) == 1 and moved[0].read_text(encoding="utf-8") == old
