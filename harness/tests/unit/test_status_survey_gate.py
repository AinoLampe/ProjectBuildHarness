"""`harness status` shows the approval of the survey in its pipeline list
(PBH-76)."""

import hashlib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.cli import app
from harness.completion import mark_unfinished
from harness.folder import ProjectFolder
from harness.journal import GateOutcome, record_gate_outcome
from tests.unit.test_cli import FIXED, seed_project

runner = CliRunner()


def _survey(folder: ProjectFolder, mode: str, text: str = "# Project state\n") -> None:
    folder.write_json_atomic(folder.spec_project_state_json, {"mode": mode})
    folder.write_text(folder.spec_project_state_md, text)


def _gate(folder: ProjectFolder, decision: str) -> None:
    """Record a decision about the survey as it is now."""
    text = folder.read_text(folder.spec_project_state_md) or ""
    record_gate_outcome(
        folder,
        GateOutcome(
            timestamp=FIXED,
            stage="survey",
            decision=decision,
            artifact_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            feedback=None,
        ),
    )


def _survey_line(folder: ProjectFolder) -> str:
    result = runner.invoke(app, ["status", "--project", str(folder.root)])
    assert result.exit_code == 0, result.output
    pipeline = result.stdout.split("Pipeline:\n")[1].split("\n")
    stages = [line.split(":")[0].strip(" -") for line in pipeline[:3]]
    assert stages == ["requirements", "survey", "concept"]
    return pipeline[1]


def test_a_survey_not_run_yet_is_pending(tmp_path: Path) -> None:
    assert _survey_line(seed_project(tmp_path)) == "  - survey: pending"


def test_a_survey_waiting_for_approval_is_pending(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    _survey(folder, "existing")

    assert _survey_line(folder) == "  - survey: pending"


@pytest.mark.parametrize("decision", ["approve", "edit", "reject"])
def test_the_decision_about_the_survey_is_shown(tmp_path: Path, decision: str) -> None:
    folder = seed_project(tmp_path)
    _survey(folder, "existing")
    _gate(folder, decision)

    assert _survey_line(folder) == f"  - survey: {decision}"


def test_an_approval_of_another_text_does_not_count(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    _survey(folder, "existing")
    _gate(folder, "approve")
    _survey(folder, "existing", "# Project state\n\nsurveyed again\n")

    assert _survey_line(folder) == "  - survey: pending"


def test_an_interrupted_survey_is_pending(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    _survey(folder, "existing")
    _gate(folder, "approve")
    mark_unfinished(folder, "survey")

    assert _survey_line(folder) == "  - survey: pending"


@pytest.mark.parametrize("decisions", [[], ["approve"]])  # a run records its auto-approval
def test_a_greenfield_project_needs_no_survey_approval(
    tmp_path: Path, decisions: list[str]
) -> None:
    folder = seed_project(tmp_path)
    _survey(folder, "greenfield")
    for decision in decisions:
        _gate(folder, decision)

    assert _survey_line(folder) == "  - survey: not needed (greenfield)"


def test_a_rejected_greenfield_survey_is_shown(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    _survey(folder, "greenfield")
    _gate(folder, "reject")

    assert _survey_line(folder) == "  - survey: reject"
