from pathlib import Path

from harness.completion import outdated_units, write_rounds_basis
from harness.folder import ProjectFolder
from harness.phases import later_phase_waits, left_over_warning

PHASES = """phases:
  - {id: phase-1, active: false}
  - {id: phase-2, active: true}
  - {id: phase-3, active: false}
stop_after_active_phase: true
"""


def _project(tmp_path: Path, deferred_phase: str | None) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_phasing_yaml, PHASES)
    if deferred_phase is not None:
        path = folder.spec_tickets_deferred_phase_dir(deferred_phase) / "020-x.md"
        folder.write_text(path, "### Epic\nE01\n")
    return folder


def test_only_a_later_phase_with_tickets_is_waited_for(tmp_path: Path) -> None:
    assert not later_phase_waits(_project(tmp_path / "a", None))
    assert later_phase_waits(_project(tmp_path / "b", "phase-3"))
    skipped = _project(tmp_path / "c", "phase-1")
    assert not later_phase_waits(skipped)
    assert "--activate" in (left_over_warning(skipped) or "")


def test_a_ticket_of_an_undeclared_phase_is_named_with_what_to_do(tmp_path: Path) -> None:
    folder = _project(tmp_path, "phase2")
    assert not later_phase_waits(folder)
    assert "does not declare" in (left_over_warning(folder) or "")


def test_a_result_from_before_the_note_stays_current(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    write_rounds_basis(folder, "E01::acceptance-test", "old")

    assert (
        outdated_units(folder, {"E01::acceptance-test": "new"}, {"E01::acceptance-test": "old"})
        == set()
    )
    assert outdated_units(folder, {"E01::acceptance-test": "new"}) == {"E01::acceptance-test"}
