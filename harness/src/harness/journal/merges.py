"""Parallel implementation (PBH-9, PBH-10): merges and sessions."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from harness.contracts import ResolutionReport
from harness.folder import ProjectFolder
from harness.journal._store import RecordList, UnitFile, serialised
from harness.journal.increments import active_increment

# -- parallel implementation (PBH-9, PBH-10) ---------------------------------

MergeStatus = Literal["clean", "resolved", "reimplemented", "escalated"]


class MergeRecord(BaseModel):
    """How one finished unit was integrated: merged cleanly, conflict
    resolved by the resolver agent, re-implemented on the updated integration
    branch, or escalated (PBH-9)."""

    timestamp: datetime
    unit: str
    status: MergeStatus
    conflicts: list[str] = []
    detail: str = ""
    increment: str | None = None


_MERGES = RecordList(MergeRecord, lambda folder: folder.journal_merges_json)


@serialised
def record_merge(folder: ProjectFolder, record: MergeRecord) -> None:
    record = record.model_copy(update={"increment": active_increment(folder)})
    _MERGES.append(folder, record)


def read_merges(folder: ProjectFolder) -> list[MergeRecord]:
    return _MERGES.read(folder)


_PENDING_MERGE = UnitFile("pending-merge.json")


class PendingMerge(BaseModel):
    """A finished parallel unit whose merge did not happen (PBH-57): the next
    run merges `commit` instead of implementing the unit again."""

    commit: str
    base_commit: str
    basis: str  # what the unit was judged against; other bases discard it
    summary: str
    rounds: int
    report: ResolutionReport | None = None


def read_pending_merge(folder: ProjectFolder, unit_id: str) -> PendingMerge | None:
    raw = _PENDING_MERGE.read(folder, unit_id)
    return None if raw is None else PendingMerge.model_validate(raw)


def write_pending_merge(folder: ProjectFolder, unit_id: str, pending: PendingMerge) -> None:
    _PENDING_MERGE.write(folder, unit_id, pending.model_dump(mode="json"))


def clear_pending_merge(folder: ProjectFolder, unit_id: str) -> None:
    _PENDING_MERGE.clear(folder, unit_id)


class SessionRecord(BaseModel):
    """One parallel session as `harness status` shows it (PBH-10)."""

    unit: str
    worktree: str
    state: Literal["running", "failed", "merged"]
    started: datetime


_SESSIONS = RecordList(SessionRecord, lambda folder: folder.journal_sessions_json)


@serialised
def update_session(folder: ProjectFolder, record: SessionRecord) -> None:
    """Insert or replace the session record of `record.unit`."""
    sessions = [s for s in read_sessions(folder) if s.unit != record.unit]
    sessions.append(record)
    _SESSIONS.write(folder, sessions)


@serialised
def clear_sessions(folder: ProjectFolder) -> None:
    _SESSIONS.write(folder, [])


def read_sessions(folder: ProjectFolder) -> list[SessionRecord]:
    return _SESSIONS.read(folder)
