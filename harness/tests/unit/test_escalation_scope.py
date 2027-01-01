"""PBH-46: an answer applies only to the increment and tickets it was given for."""

import hashlib
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.cli import app
from harness.completion import set_aside_results
from harness.folder import ProjectFolder
from harness.journal import (
    EscalationRecord,
    GateOutcome,
    IncrementRecord,
    latest_escalation_for,
    open_escalations,
    read_escalations,
    record_escalation,
    record_gate_outcome,
    resolve_escalation,
    write_increment,
)
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.pipeline import build
from tests.fakes.scripts import clean_files, two_ticket_script

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _increment(folder: ProjectFolder, number: int) -> None:
    write_increment(
        folder,
        IncrementRecord(id=f"inc-{number:04d}", requirements_sha256="x" * 64, started_at=NOW),
    )


def _escalate(folder: ProjectFolder) -> None:
    record_escalation(
        folder,
        EscalationRecord(timestamp=NOW, kind="ambiguity", ticket="T-010", context="which db?"),
    )


def _new_increment(folder: ProjectFolder) -> None:
    _increment(folder, 2)
    (folder.journal_dir / "build.json").unlink(missing_ok=True)


def _new_freeze(folder: ProjectFolder) -> None:
    set_aside_results(folder, folder.spec_invalidated_dir / "v2", new_tickets=True)


@pytest.mark.parametrize("change", [_new_increment, _new_freeze])
@pytest.mark.parametrize("answered", [True, False], ids=["answered", "open"])
def test_an_older_escalation_does_not_apply(tmp_path: Path, change: object, answered: bool) -> None:
    folder = ProjectFolder(tmp_path)
    _increment(folder, 1)
    _escalate(folder)
    if answered:
        resolve_escalation(folder, "T-010", "use SQLite", NOW)
    history = len(read_escalations(folder))

    assert callable(change)
    change(folder)

    assert latest_escalation_for(folder, "T-010") is None
    assert open_escalations(folder) == []
    assert len(read_escalations(folder)) == history
    with pytest.raises(ValueError, match="no open escalation"):
        resolve_escalation(folder, "T-010", "late answer", NOW)

    _escalate(folder)
    assert [e.ticket for e in open_escalations(folder)] == ["T-010"]


def test_status_shows_only_approvals_of_the_current_increment(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML)
    _increment(folder, 1)
    folder.write_text(folder.spec_concept_md, "# Concept\n")
    approved = hashlib.sha256(b"# Concept\n").hexdigest()
    record_gate_outcome(
        folder,
        GateOutcome(timestamp=NOW, stage="concept", decision="approve", artifact_hash=approved),
    )

    def _status() -> str:
        return CliRunner().invoke(app, ["status", "--project", str(tmp_path)]).stdout

    assert "concept: approve" in _status()
    _increment(folder, 2)
    assert "concept: pending" in _status()


@pytest.mark.parametrize("change", ["concept", "requirements", "from-implement"])
def test_an_answer_in_the_pipeline(tmp_path: Path, change: str) -> None:
    orchestrator, folder = build(tmp_path, CONFIG_YAML, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer(failing={"T-010"})
    assert orchestrator.run().halt_reason == "escalation"
    resolve_escalation(folder, "T-010", "use SQLite", NOW)

    agent = ParallelAgent({})
    orchestrator, folder = build(tmp_path, CONFIG_YAML, agent)
    folder.write_text(folder.requirements_md, "build an authenticated project API")
    script = two_ticket_script()
    if change == "from-implement":
        orchestrator.invalidate_from("implement")
        script = []
    elif change == "concept":
        concept = folder.spec_concept_md
        concept.write_text(concept.read_text("utf-8") + "\nMore.\n", encoding="utf-8")
        script = script[-2:]
    else:
        folder.write_text(folder.requirements_md, "build something else")
        shutil.rmtree(folder.src_dir)  # nothing to survey
    text = FakeTextAdapter(script=script)
    orchestrator.concept_adapter = orchestrator.guidelines_adapter = text
    orchestrator.tickets_adapter = text
    assert not orchestrator.run().halted

    prompts = [prompt for _kind, unit, _dir, prompt in agent.calls if unit == "T-010"]
    # the answer survives only when the tickets stay the same
    assert ("use SQLite" in prompts[0]) is (change == "from-implement")
