"""PBH-47: the guidelines stage may not change the concept on its own."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import app
from harness.concept_change import read_change
from harness.folder import ProjectFolder
from harness.gates import GateResponse
from harness.journal import latest_gate_outcome
from harness.orchestrator import Orchestrator
from harness.stages.concept import sync_phasing
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import single_epic_script
from tests.unit.test_orchestrator import (
    ALL_READY_JSON,
    CONFIG_YAML,
    GUIDELINES_TEXT,
    NO_BLOCKING,
    READY_CONCEPT,
    setup_orchestrator,
)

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
    tmp_path: Path, concept_gate: str, *extra: str
) -> tuple[Orchestrator, ProjectFolder, FakeTextAdapter]:
    config = CONFIG_YAML.replace("concept: auto_approve", f"concept: {concept_gate}")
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
    orchestrator.gate_io = lambda artifact: (shown.append(artifact), GateResponse("approve"))[1]

    orchestrator.run()

    change = next(a for a in shown if "proposes to change" in a)
    assert "guidelines want SOAP" in change and "+Storage is relational." in change
    assert _frozen_concept(folder) == REVISED
    assert read_change(folder) is None


def test_a_rejected_change_keeps_the_concept_and_adapts_the_guidelines(tmp_path: Path) -> None:
    orchestrator, folder, text = _setup(tmp_path, "interactive", GUIDELINES_TEXT)

    def answer(artifact: str) -> GateResponse:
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
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML)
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

    sync_phasing(folder)

    assert folder.read_text(folder.spec_phasing_yaml) == "phases: []\n"
