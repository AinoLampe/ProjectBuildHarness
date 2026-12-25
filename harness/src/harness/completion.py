"""When does a result count as done? (PBH-43 and the tickets built on it.)

A file on disk says that a step *started*, not that it finished. Everything
that asks "is this done already?" goes through this module:

* **Stages** write several files. A stage is marked unfinished before it starts
  and unmarked when all its steps are through; an unfinished stage's partial
  output is moved aside and the stage runs again. No mark means finished, so
  projects from before the marks keep working.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

from harness.folder import ProjectFolder

_UNFINISHED = "unfinished-stages.json"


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
