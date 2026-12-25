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
  results aside (never deleting) and starts the next build (PBH-38).
"""

import shutil
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from harness.folder import ProjectFolder
from harness.journal import active_increment

_UNFINISHED = "unfinished-stages.json"
_BUILD = "build.json"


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


def set_aside_results(folder: ProjectFolder, destination: Path) -> bool:
    """Move every unit result (progress and review rounds) to
    `destination/journal/`, so that all units are implemented again.
    Returns whether there was anything to move."""
    journal = folder.journal_dir
    results = [
        path
        for path in (
            folder.journal_progress_md,
            folder.journal_progress_json,
            journal / "tickets",
            folder.journal_epics_dir,
        )
        if path.is_file() or any(p.is_file() for p in path.rglob("*"))
    ]
    if not results:
        return False
    # written first: if the moves are interrupted, the rest still counts as a rebuild
    folder.write_json_atomic(
        journal / _BUILD,
        {"increment": active_increment(folder), "number": build_number(folder) + 1},
    )
    for path in results:
        target = destination / "journal" / path.relative_to(journal)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))
    return True


def _build(folder: ProjectFolder) -> dict[str, object]:
    raw = folder.read_json(folder.journal_dir / _BUILD, required=False)
    return cast("dict[str, object]", raw) if raw else {}


def build_number(folder: ProjectFolder) -> int:
    """How often results were set aside in the active increment."""
    record = _build(folder)
    if record.get("increment") != active_increment(folder):
        return 0
    return cast("int", record.get("number", 0))


def is_rebuild(folder: ProjectFolder) -> bool:
    """Whether code from an earlier build of this increment may already exist."""
    return build_number(folder) > 0
