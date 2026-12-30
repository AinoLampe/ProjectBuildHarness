"""The Phasing section of the concept is optional, and its heading may carry a
number or simple formatting (PBH-86)."""

from pathlib import Path

import pytest

from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.stages.concept import (
    ConceptStage,
    check_phasing,
    extract_phasing_yaml,
    phasing_notice,
)
from tests.fakes.fake_interview import auto_answers, readiness_json
from tests.fakes.fake_text import FakeTextAdapter
from tests.unit.test_concept_stage import NO_BLOCKING_QUESTIONS, READY_CONCEPT_WITH_PHASING, gen

NONE = "phases: []\nstop_after_active_phase: false\n"
HEADINGS = [
    "## 11. Phasing",
    "## 11 Phasing",
    "## 11) Phasing",
    "## 11.2 Phasing",
    "## **Phasing**",
    "## **11. Phasing**",
    "## 11. **Phasing**",
    "## _Phasing_",
    "### Phasing",
]
BODY = READY_CONCEPT_WITH_PHASING.split("## Phasing")[0]
BLOCK = READY_CONCEPT_WITH_PHASING.split("## Phasing")[1]
SILENT = {
    "missing": BODY,
    "no expected phrase": BODY + "## Phasing\nEverything is built at once.\n",
}
SPOKEN = {heading: f"{BODY}{heading}\nNo phasing is needed.\n" for heading in HEADINGS}


@pytest.mark.parametrize("concept", [*SILENT.values(), *SPOKEN.values()])
@pytest.mark.parametrize("policy", ["single", "concept_decides"])
def test_none_of_them_stops_the_stage(concept: str, policy: str, tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_QUESTIONS),
            gen(concept),
            gen(NO_BLOCKING_QUESTIONS),
            # the self-check reports the phasing decision as missing
            gen(readiness_json(phasing_decision=policy != "single")),
        ]
    )

    ConceptStage(folder=folder, max_rounds=3, ask_user=auto_answers, phasing_policy=policy).run(
        folder, adapter, ""
    )

    assert len(adapter.calls) == 4  # no interview round about phasing, no revision
    assert folder.read_text(folder.spec_phasing_yaml) == NONE


@pytest.mark.parametrize("heading", HEADINGS)
def test_phases_under_any_of_the_headings_give_the_same_file(heading: str) -> None:
    assert extract_phasing_yaml(f"{BODY}{heading}{BLOCK}") == extract_phasing_yaml(
        READY_CONCEPT_WITH_PHASING
    )


def test_the_section_with_the_block_wins() -> None:
    concept = f"{BODY}## 3. Phasing of the data import\nIn batches.\n\n## 9. Phasing{BLOCK}"

    assert "phase-1" in extract_phasing_yaml(concept)


def test_a_mention_in_a_sentence_is_not_a_heading() -> None:
    concept = f"See the ## Phasing part below.\n\n## Phasing{BLOCK}"

    assert "phase-1" in extract_phasing_yaml(concept)


@pytest.mark.parametrize(
    "section",
    [
        "```yaml\nphases: nonsense\n```",
        "```yaml\nother: 1\n```",
        "phases:\n  - id: phase-1\n    active: true",
        "```phasing.yaml\nphases:\n  - id: phase-1\n```",
    ],
)
def test_a_block_with_mistakes_is_still_an_error(section: str) -> None:
    with pytest.raises(StageError):
        extract_phasing_yaml(f"{BODY}## 11. Phasing\n{section}\n")


@pytest.mark.parametrize("concept", list(SILENT.values()))
def test_a_silent_concept_gets_a_notice(concept: str) -> None:
    assert "built in one go" in (phasing_notice(concept) or "")


@pytest.mark.parametrize("concept", [SPOKEN["## 11. Phasing"], READY_CONCEPT_WITH_PHASING])
def test_a_concept_that_says_it_gets_none(concept: str) -> None:
    assert phasing_notice(concept) is None


@pytest.mark.parametrize("concept", list(SILENT.values()))
def test_declared_phases_cannot_be_dropped_silently(concept: str, tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_phasing_yaml, extract_phasing_yaml(READY_CONCEPT_WITH_PHASING))

    with pytest.raises(StageError, match="has lost its"):
        check_phasing(folder, concept, "concept_decides")


@pytest.mark.parametrize("heading", ["## 11 - Phasing", "## 11: Phasing", "## Delivery phasing"])
def test_declared_phases_are_not_dropped_under_another_heading(heading: str) -> None:
    concept = (
        f"# Concept\n\n{heading}\n\n```yaml\nphases:\n  - id: p1\n    name: One\n"
        "    active: true\nstop_after_active_phase: true\n```\n"
    )

    assert "id: p1" in extract_phasing_yaml(concept)


def test_an_empty_inline_phase_list_declares_no_phases() -> None:
    concept = "# Concept\n\n## Phasing\n\nphases: []\n"

    assert "phases: []" in extract_phasing_yaml(concept)
