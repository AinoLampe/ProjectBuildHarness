"""PBH-47: the guidelines stage may not change the concept on its own."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import app
from harness.concept_change import read_change
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest, GateResponse
from harness.journal import latest_gate_outcome
from harness.orchestrator import Orchestrator
from harness.stages.concept import sync_phasing
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_interview import ALL_READY_JSON
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import single_epic_script
from tests.fakes.pipeline import setup_orchestrator
from tests.fakes.scripts import (
    CONSOLIDATION_NO_CONFLICT,
    GUIDELINES_TEXT,
    NO_BLOCKING,
    READY_CONCEPT,
)

NO_CONFLICT = CONSOLIDATION_NO_CONFLICT
REVISED = READY_CONCEPT.replace("# Concept", "# Concept\n\nStorage is relational.", 1)
CONFLICT = json.dumps(
    {
        "conflict_found": True,
        "conflict": "guidelines want SOAP",
        "resolution": "say relational",
        "revised_concept": REVISED,
    }
)


def _setup(
    tmp_path: Path, concept_gate: str, *extra: str, guidelines_gate: str = "auto_approve"
) -> tuple[Orchestrator, ProjectFolder, FakeTextAdapter]:
    config = CONFIG_YAML.replace("concept: auto_approve", f"concept: {concept_gate}")
    config = config.replace("guidelines: auto_approve", f"guidelines: {guidelines_gate}")
    orchestrator, folder, text, _coding = setup_orchestrator(tmp_path, config_text=config)
    text.keep_pending(0)
    texts = [NO_BLOCKING, READY_CONCEPT, NO_BLOCKING, ALL_READY_JSON, GUIDELINES_TEXT, CONFLICT]
    texts += extra
    text.queue(*[GenerationResult(text=t, usage=TokenUsage(1, 1)) for t in texts])
    text.queue(*single_epic_script())
    return orchestrator, folder, text


def _frozen_concept(folder: ProjectFolder) -> str:
    version = sorted(p for p in folder.spec_lock_dir.iterdir() if p.is_dir())[-1]
    return (version / "concept.md").read_text(encoding="utf-8")


def test_an_approved_change_is_shown_with_its_reason_and_frozen(tmp_path: Path) -> None:
    orchestrator, folder, _text = _setup(tmp_path, "interactive")
    shown: list[str] = []
    orchestrator.gate_io = lambda artifact: (shown.append(artifact.text), GateResponse("approve"))[
        1
    ]

    orchestrator.run()

    change = next(a for a in shown if "proposes to change" in a)
    assert "guidelines want SOAP" in change and "+Storage is relational." in change
    assert _frozen_concept(folder) == REVISED
    assert read_change(folder) is None


def test_a_rejected_change_keeps_the_concept_and_adapts_the_guidelines(tmp_path: Path) -> None:
    orchestrator, folder, text = _setup(tmp_path, "interactive", GUIDELINES_TEXT, NO_CONFLICT)

    def answer(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        if "proposes to change" in artifact:
            return GateResponse("reject", feedback="keep REST")
        return GateResponse("approve")

    orchestrator.gate_io = answer

    result = orchestrator.run()

    assert not result.halted
    assert _frozen_concept(folder) == READY_CONCEPT
    assert folder.read_text(folder.spec_concept_md) == READY_CONCEPT
    names = [name for name, _v in text.templates]
    assert names.count("guidelines") == 2 and names.count("brainstorm") == 1
    assert "keep REST" in text.calls[6][0]
    outcome = latest_gate_outcome(folder, "guidelines")
    assert outcome is not None and outcome.decision == "approve"


def test_auto_approve_takes_the_change(tmp_path: Path) -> None:
    orchestrator, folder, _text = _setup(tmp_path, "auto_approve")

    orchestrator.run()

    assert _frozen_concept(folder) == REVISED


PHASED = """# Concept

## Phasing

```yaml
phases:
  - {id: phase-1, active: true}
  - {id: phase-2, active: false}
stop_after_active_phase: true
```
"""


def test_phasing_follows_an_edited_concept_and_keeps_the_active_phase(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML + "  phasing: concept_decides\n")
    folder.write_text(
        folder.spec_phasing_yaml,
        "phases:\n- {id: phase-1, active: false}\n- {id: phase-2, active: true}\n"
        "stop_after_active_phase: true\n",
    )
    folder.write_text(folder.spec_concept_md, PHASED)
    edited = tmp_path / "new.md"
    edited.write_text(PHASED.replace("phase-2, active", "phase-2, name: Export, active"), "utf-8")

    result = CliRunner().invoke(
        app, ["gate", "--project", str(tmp_path), "--stage", "concept", "--edit", str(edited)]
    )

    assert result.exit_code == 0, result.output
    phasing = folder.read_text(folder.spec_phasing_yaml) or ""
    assert "name: Export" in phasing
    assert "- id: phase-2\n  name: Export\n  active: true" in phasing


@pytest.mark.parametrize("concept", ["# Concept without phasing\n"])
def test_a_concept_without_a_phasing_section_leaves_the_file(tmp_path: Path, concept: str) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_phasing_yaml, "phases: []\n")
    folder.write_text(folder.spec_concept_md, concept)

    sync_phasing(folder, "single")

    assert folder.read_text(folder.spec_phasing_yaml) == "phases: []\n"


def test_later_rewrites_still_keep_the_concept_and_earlier_feedback(tmp_path: Path) -> None:
    extra = (GUIDELINES_TEXT, CONFLICT, GUIDELINES_TEXT, CONFLICT)
    orchestrator, folder, text = _setup(
        tmp_path, "interactive", *extra, guidelines_gate="interactive"
    )
    answers = iter(["reject", "approve"])

    def answer(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        if "proposes to change" in artifact:
            return GateResponse("reject", feedback="keep REST")
        if artifact.startswith("# Guidelines") and next(answers, "") == "reject":
            return GateResponse("reject", feedback="add linting")
        return GateResponse("approve")

    orchestrator.gate_io = answer

    orchestrator.run()

    prompts = [
        prompt
        for (prompt, _files), (name, _v) in zip(text.calls, text.templates, strict=True)
        if name == "guidelines"
    ]
    assert len(prompts) == 3
    assert "add linting" in prompts[2] and "keep REST" in prompts[2]
    assert read_change(folder) is not None
    assert _frozen_concept(folder) == READY_CONCEPT


@pytest.mark.parametrize(
    ("edit", "frozen"),
    [(READY_CONCEPT, READY_CONCEPT), (REVISED + "\nMine.\n", REVISED + "\nMine.\n")],
)
def test_an_edited_change_rewrites_the_guidelines(tmp_path: Path, edit: str, frozen: str) -> None:
    orchestrator, folder, text = _setup(tmp_path, "interactive", GUIDELINES_TEXT, NO_CONFLICT)

    def answer(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        if "proposes to change" in artifact:
            return GateResponse("edit", edited_artifact=edit)
        return GateResponse("approve")

    orchestrator.gate_io = answer

    orchestrator.run()

    assert [name for name, _v in text.templates].count("guidelines") == 2
    assert _frozen_concept(folder) == frozen


def test_a_proposal_with_unusable_phasing_is_not_taken(tmp_path: Path) -> None:
    broken = REVISED.replace(
        "No phasing is needed for this project.", "```yaml\nphases: nonsense\n```"
    )
    conflict = CONFLICT.replace(json.dumps(REVISED), json.dumps(broken))
    orchestrator, folder, text = _setup(tmp_path, "auto_approve", GUIDELINES_TEXT, NO_CONFLICT)
    text.keep_pending(5)
    text.queue(
        *[
            GenerationResult(text=t, usage=TokenUsage(1, 1))
            for t in (conflict, GUIDELINES_TEXT, NO_CONFLICT)
        ]
    )
    text.queue(*single_epic_script())

    orchestrator.run()

    assert folder.read_text(folder.spec_concept_md) == READY_CONCEPT


def test_a_second_proposal_after_an_edit_is_asked_before_the_freeze(tmp_path: Path) -> None:
    mine = REVISED + "\nMine.\n"
    second = CONFLICT.replace("Storage is relational.", "Storage is a file.")
    orchestrator, folder, _text = _setup(
        tmp_path, "interactive", GUIDELINES_TEXT, second, GUIDELINES_TEXT, NO_CONFLICT
    )
    asked: list[str] = []

    def answer(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        if "proposes to change" not in artifact:
            return GateResponse("approve")
        asked.append(artifact)
        if len(asked) == 1:
            return GateResponse("edit", edited_artifact=mine)
        return GateResponse("reject", feedback="no")

    orchestrator.gate_io = answer

    orchestrator.run()

    assert len(asked) == 2
    assert _frozen_concept(folder) == mine
