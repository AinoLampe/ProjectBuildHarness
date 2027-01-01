"""The active increment, which every later record is tagged with."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, Protocol, Self

from pydantic import BaseModel

from harness.core.ids import format_increment_id
from harness.folder import ProjectFolder
from harness.journal._store import serialised


class IncrementRecord(BaseModel):
    """The active increment (T-620): one immediate requirements document
    applied to the project folder, identified by `inc-NNNN` plus the content
    hash of `requirements.md`."""

    id: str
    requirements_sha256: str
    started_at: datetime
    status: Literal["active", "archived"] = "active"


def read_increment(folder: ProjectFolder) -> IncrementRecord | None:
    raw = folder.read_json(folder.spec_increment_json, required=False)
    return IncrementRecord.model_validate(raw) if raw else None


@serialised
def write_increment(folder: ProjectFolder, record: IncrementRecord) -> None:
    folder.write_json_atomic(folder.spec_increment_json, record.model_dump(mode="json"))


def active_increment(folder: ProjectFolder) -> str | None:
    """The id of the active increment, or `None` before one was created."""
    record = read_increment(folder)
    return record.id if record is not None and record.status == "active" else None


def next_increment_id(folder: ProjectFolder) -> str:
    """`inc-NNNN` with NNNN = 1 + the number of archived increments."""
    history = folder.spec_history_dir
    archived = sum(1 for p in history.iterdir() if p.is_dir()) if history.is_dir() else 0
    return format_increment_id(archived + 1)


class _Stamped(Protocol):
    increment: str | None

    def model_copy(self, *, update: Mapping[str, Any]) -> Self: ...


def stamped[T: _Stamped](folder: ProjectFolder, record: T) -> T:
    """Tag `record` with the active increment unless the caller already
    supplied one (T-620)."""
    if record.increment is not None:
        return record
    return record.model_copy(update={"increment": active_increment(folder)})
