"""When does a result count as done? (PBH-43 and the tickets built on it.)

A file on disk says that a step *started*, not that it finished. Everything
that asks "is this done already?" goes through this module:

* **Stages** write several files. A stage is marked unfinished before it starts
  and unmarked when all its steps are through; an unfinished stage's partial
  output is moved aside and the stage runs again. No mark means finished, so
  projects from before the marks keep working.
* **Units** (tickets and epic gates) are done when `progress.json` or a passed
  review round says so. Both belong to one *build*: the tickets they were made
  from. Writing the tickets anew, or asking to implement again, moves all
  results aside (never deleting) and starts the next build (PBH-38). A result
  also remembers its *basis*, a hash of the ticket or epic text: after a hand
  edit it no longer counts.
"""

import hashlib
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from harness.core.hashing import sha256_text
from harness.folder import ProjectFolder
from harness.journal import (
    GateOutcome,
    active_increment,
    archive_rounds,
    build_number,
    edited_before_rerun,
    latest_gate_outcome,
    read_progress,
    set_aside_count,
    stage_files,
)

_UNFINISHED = "unfinished-stages.json"
_BUILD = "build.json"
_ACTIVATED = "activated-tests.json"
_BASIS = "basis.json"


def unfinished_stages(folder: ProjectFolder) -> list[str]:
    raw = folder.read_json(folder.journal_dir / _UNFINISHED, required=False)
    return cast("list[str]", raw) if raw else []


def _write(folder: ProjectFolder, stages: list[str]) -> None:
    folder.write_json_atomic(folder.journal_dir / _UNFINISHED, stages)


def mark_unfinished(folder: ProjectFolder, stage: str) -> None:
    _write(folder, sorted({*unfinished_stages(folder), stage}))


def mark_finished(folder: ProjectFolder, stage: str) -> None:
    _write(folder, [s for s in unfinished_stages(folder) if s != stage])


@contextmanager
def stage_steps(folder: ProjectFolder, stage: str) -> Generator[None]:
    """Run all steps of `stage` inside this block: it stays marked unfinished
    if anything interrupts it."""
    mark_unfinished(folder, stage)
    yield
    mark_finished(folder, stage)


def _text_changed(path: Path, outcome: GateOutcome) -> bool:
    # text, not bytes: newlines are translated on write, and the recorded hash
    # is of the text in memory
    text = path.read_text(encoding="utf-8")
    return sha256_text(text) != outcome.artifact_hash


def edited_since(folder: ProjectFolder, stage: str, path: Path, outcome: GateOutcome) -> bool:
    """Whether the user has edited the result `outcome` was decided about:
    `path`, which was shown, or any other file of the stage (PBH-77). A
    decision recorded by an older harness knows `path` only."""
    if not path.is_file():
        return False
    others = outcome.files is not None and stage_files(folder, stage) != outcome.files
    return _text_changed(path, outcome) or others


def approval_state(folder: ProjectFolder, stage: str, path: Path) -> str:
    """Where the approval of `stage`, whose result is `path`, stands for the
    next run: `approve`, `edit`, `reject` or `pending`. A decision holds for
    the text it was given for: after a hand edit, a stage run again or an
    interrupted one it has to be asked again (T-320, PBH-43)."""
    outcome = latest_gate_outcome(folder, stage)
    if outcome is None:
        return "pending"
    if outcome.decision != "reject" and edited_before_rerun(folder, stage):
        return "pending"  # an edit of the user was replaced: they look first (PBH-78)
    if outcome.increment not in (None, active_increment(folder)):
        return "pending"  # decided for an earlier increment (T-620)
    changed = path.is_file() and _text_changed(path, outcome)
    if outcome.decision == "reject":
        # the run regenerates, unless the user has edited what they rejected
        edited = edited_since(folder, stage, path, outcome)
        return "pending" if edited and stage not in unfinished_stages(folder) else "reject"
    if changed or not path.is_file() or stage in unfinished_stages(folder):
        return "pending"
    return outcome.decision


def _record(folder: ProjectFolder) -> dict[str, object]:
    raw = folder.read_json(folder.journal_dir / _BUILD, required=False)
    return cast("dict[str, object]", raw) if raw else {}


def built_units(folder: ProjectFolder) -> set[str]:
    """Units an earlier build of this increment had finished; their code may
    still be in the project. (`build.json` is archived with the increment.)"""
    return set(cast("list[str]", _record(folder).get("units", [])))


def record_activated_tests(folder: ProjectFolder, epic_id: str, targets: list[Path]) -> None:
    """Remember which files in `tests/` this build's acceptance tests became."""
    path = folder.journal_epics_dir / epic_id / _ACTIVATED
    known = cast("list[str]", folder.read_json(path, required=False) or [])
    added = [target.relative_to(folder.root).as_posix() for target in targets]
    folder.write_json_atomic(path, sorted({*known, *added}))


def _activated_tests(folder: ProjectFolder, epic_id: str) -> list[str]:
    path = folder.journal_epics_dir / epic_id / _ACTIVATED
    return cast("list[str]", folder.read_json(path, required=False) or [])


def finish_set_aside(folder: ProjectFolder) -> None:
    """Complete the moves of `set_aside_results`, also after an interruption."""
    record = _record(folder)
    pending = cast("dict[str, object] | None", record.get("pending"))
    if pending is None:
        return
    destination = folder.root / cast("str", pending["to"])
    for name in cast("list[str]", pending["paths"]):
        source, target = folder.root / name, destination / name
        if source.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
    del record["pending"]
    folder.write_json_atomic(folder.journal_dir / _BUILD, record)


def _move(folder: ProjectFolder, paths: list[Path], units: set[str], destination: Path) -> None:
    free, number = destination, 1
    while free.exists():
        number += 1
        free = destination.with_name(f"{destination.name}-{number}")
    folder.write_json_atomic(
        folder.journal_dir / _BUILD,
        {
            **_record(folder),
            "units": sorted(built_units(folder) | units),
            # written before the first move, so that it can be completed
            "pending": {
                "to": free.relative_to(folder.root).as_posix(),
                "paths": [p.relative_to(folder.root).as_posix() for p in paths],
            },
        },
    )
    finish_set_aside(folder)


def set_aside_results(
    folder: ProjectFolder, destination: Path, *, new_tickets: bool = False
) -> bool:
    """Move every unit result (progress, review rounds, activated acceptance
    tests) to `destination`, so that all units are implemented again.
    Returns whether there was anything to move. With `new_tickets` a new build
    starts either way: escalations raised before no longer apply (PBH-46)."""
    finish_set_aside(folder)
    if new_tickets:
        folder.write_json_atomic(
            folder.journal_dir / _BUILD, {**_record(folder), "number": build_number(folder) + 1}
        )
    epics = folder.journal_epics_dir
    results = [
        path
        for path in (
            folder.journal_progress_md,
            folder.journal_progress_json,
            folder.journal_tickets_dir,
            epics,
        )
        if path.is_file() or any(p.is_file() for p in path.rglob("*"))
    ]
    if not results:
        return False
    units = {entry.ticket for entry in read_progress(folder)}
    tests: list[Path] = []
    if epics.is_dir():
        for epic in sorted(p for p in epics.iterdir() if p.is_dir()):
            units |= {f"{epic.name}::{p.name}" for p in epic.iterdir() if p.is_dir()}
            tests += [folder.root / name for name in _activated_tests(folder, epic.name)]
    if folder.journal_tickets_dir.is_dir():
        units |= {p.name for p in folder.journal_tickets_dir.iterdir() if p.is_dir()}
    folder.write_json_atomic(
        folder.journal_dir / _BUILD,
        {**_record(folder), "moves": set_aside_count(folder) + 1},
    )
    _move(folder, [*tests, *results], units, destination)
    return True


def set_aside_tests(folder: ProjectFolder, epic_id: str, destination: Path) -> None:
    """Move the activated acceptance tests of one outdated epic aside."""
    tests = [folder.root / name for name in _activated_tests(folder, epic_id)]
    if any(path.exists() for path in tests):
        _move(folder, tests, set(), destination)


# -- the basis of one unit's result --------------------------------------------


def basis_of(*texts: str) -> str:
    digest = hashlib.sha256()
    for text in texts:
        digest.update(text.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def write_rounds_basis(folder: ProjectFolder, unit_id: str, basis: str) -> None:
    folder.write_json_atomic(folder.journal_unit_dir(unit_id) / _BASIS, {"basis": basis})


def outdated_units(
    folder: ProjectFolder, bases: dict[str, str], also: dict[str, str] | None = None
) -> set[str]:
    """Units whose latest result was made from another text than `bases` has
    now. Their stored rounds are archived. Results without a basis (older
    projects) count, and so do those made from `also`'s basis of the unit."""
    also = also or {}
    latest = {entry.ticket: entry.basis for entry in read_progress(folder)}
    outdated: set[str] = set()
    for unit, basis in bases.items():
        path = folder.journal_unit_dir(unit) / _BASIS
        raw = cast("dict[str, str] | None", folder.read_json(path, required=False))
        current = (basis, also.get(unit, basis))
        if raw is not None and raw["basis"] not in current:
            archive_rounds(folder, unit)
            write_rounds_basis(folder, unit, basis)
            outdated.add(unit)
        if latest.get(unit) not in (None, *current):
            outdated.add(unit)
    return outdated
