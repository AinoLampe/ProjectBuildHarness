"""What `harness run --from <stage>` moves aside, and that frozen specs written
earlier are still accepted (PBH-98)."""

from pathlib import Path

import pytest

from harness.core.hashing import sha256_text
from harness.folder import ProjectFolder
from harness.freeze import read_frozen
from tests.fakes.pipeline import setup_orchestrator

_REQUIREMENTS = [
    "spec/requirements-normalised.md",
    "spec/requirements-normalised.json",
    "spec/project-state.md",
    "spec/project-state.json",
]
_CONCEPT = [
    "spec/interview.json",
    "spec/concept.md",
    "spec/open-questions.md",
    "spec/phasing.yaml",
]
_TICKETS = ["spec/tickets/000-overview.md", "spec/tickets/010-a.md", "tickets.zip"]
_RESULTS = ["journal/progress.json", "journal/tickets/T-010/round-01-review.json"]
_ALL = [*_REQUIREMENTS, *_CONCEPT, "spec/guidelines.md", "spec/checks.yaml", *_TICKETS, *_RESULTS]
_MOVED = {
    "requirements": [*_REQUIREMENTS, *_CONCEPT, "spec/guidelines.md", *_TICKETS],
    "concept": [*_CONCEPT, "spec/guidelines.md", *_TICKETS],
    "guidelines": ["spec/guidelines.md", *_TICKETS],
    "tickets": _TICKETS,
    "implement": _RESULTS,
}


@pytest.mark.parametrize("stage", _MOVED)
def test_run_from_moves_the_files_of_the_stage_and_what_follows(tmp_path: Path, stage: str) -> None:
    orchestrator, folder, _text, _coding = setup_orchestrator(tmp_path)
    for name in _ALL:
        folder.write_text(folder.root / name, "[]" if name.endswith(".json") else "x")

    orchestrator.invalidate_from(stage)

    assert {name for name in _ALL if not (folder.root / name).exists()} == set(_MOVED[stage])
    if stage != "implement":  # by name, the ticket files in their directory
        moved = {
            path.relative_to(aside).as_posix()
            for aside in folder.spec_invalidated_dir.iterdir()
            for path in aside.rglob("*")
            if path.is_file()
        }
        assert moved == {name.removeprefix("spec/") for name in _MOVED[stage]}


def test_a_manifest_written_before_the_change_is_accepted(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    version = folder.spec_lock_dir / "20260101T000000Z"
    folder.write_text(version / "concept.md", "# Concept")
    folder.write_text(version / "guidelines.md", "# Guidelines")
    folder.write_text(version / "checks.yaml", "test: [pytest]\n")
    folder.write_text(
        version / "manifest.json",
        '{\n  "version": "20260101T000000Z",\n'
        f'  "concept_hash": "{sha256_text("# Concept")}",\n'
        f'  "guidelines_hash": "{sha256_text("# Guidelines")}",\n'
        f'  "checks_hash": "{sha256_text("test: [pytest]" + chr(10))}"\n}}',
    )

    frozen = read_frozen(folder, "20260101T000000Z")

    assert frozen.concept_text == "# Concept"
    assert frozen.checks is not None and frozen.checks.test == ["pytest"]
    assert frozen.requirements_hash is None and frozen.requirements_text == ""
    assert frozen.project_state_hash is None and frozen.project_state_text == ""
