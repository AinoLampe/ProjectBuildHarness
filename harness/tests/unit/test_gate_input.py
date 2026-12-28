"""PBH-53: a typing error at an approval asks again."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.cli import app, interactive_gate_io
from harness.editor import edit_text
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest
from harness.journal import latest_gate_outcome
from tests.test_e2e_pipeline import CONFIG_YAML as CONFIG


def _answers(monkeypatch: pytest.MonkeyPatch, *answers: str) -> None:
    replies = iter(answers)

    def prompt(*_args: object, **_kwargs: object) -> str:
        return next(replies)

    monkeypatch.setattr(cli_module.typer, "prompt", prompt)


def test_an_unknown_answer_asks_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _answers(monkeypatch, "aprove", "", "approve")

    assert interactive_gate_io(ApprovalRequest("# Concept", "concept")).decision == "approve"
    assert "Unknown answer 'aprove'" in capsys.readouterr().out


def test_an_editor_that_cannot_start_returns_to_the_question(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("VISUAL", "/no/such/editor")
    _answers(monkeypatch, "edit", "reject", "not this")

    response = interactive_gate_io(ApprovalRequest("# Concept", "concept"))

    assert (response.decision, response.feedback) == ("reject", "not this")
    assert "Could not start the editor" in capsys.readouterr().err


def test_an_editor_that_fails_returns_to_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VISUAL", "false")
    _answers(monkeypatch, "edit", "approve")

    assert interactive_gate_io(ApprovalRequest("# Concept", "concept")).decision == "approve"
    assert edit_text("x") is None


@pytest.mark.parametrize("stage", ["requirements", "survey", "concept", "guidelines", "tickets"])
def test_gate_supports_every_stage_with_an_approval(tmp_path: Path, stage: str) -> None:
    folder = ProjectFolder(tmp_path)
    args = ["gate", "--project", str(tmp_path), "--stage", stage, "--approve"]
    missing = CliRunner().invoke(app, args)
    assert missing.exit_code == 1 and "no " + stage + " result yet" in missing.output
    path = {
        "requirements": folder.spec_requirements_normalised_md,
        "survey": folder.spec_project_state_md,
        "concept": folder.spec_concept_md,
        "guidelines": folder.spec_guidelines_md,
        "tickets": folder.spec_tickets_dir / "000-overview.md",
    }[stage]
    folder.write_text(path, "# x\n")
    folder.write_text(folder.harness_config_yaml, CONFIG)

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    outcome = latest_gate_outcome(folder, stage)
    assert outcome is not None and outcome.decision == "approve"


def test_the_help_lists_exactly_these_stages() -> None:
    output = CliRunner().invoke(app, ["gate", "--help"], env={"COLUMNS": "200"}).output
    assert "requirements, survey, concept, guidelines, tickets" in " ".join(output.split())
    assert "implement." not in output
