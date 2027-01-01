"""Decisions and the progress of finished work."""

from datetime import datetime

from pydantic import BaseModel

from harness.folder import ProjectFolder
from harness.journal._store import RecordList, serialised
from harness.journal.increments import stamped


class DecisionRecord(BaseModel):
    """A conflict or ambiguity resolution (concept-wins precedence or an
    escalation), recorded for human audit and orchestrator reasoning."""

    timestamp: datetime
    ticket: str | None = None
    conflict: str
    resolution: str
    reasoning: str
    increment: str | None = None


_DECISIONS = RecordList(
    DecisionRecord,
    lambda folder: folder.journal_decisions_json,
    md_path=lambda folder: folder.journal_decisions_md,
    heading="Decisions",
)


@serialised
def record_decision(folder: ProjectFolder, decision: DecisionRecord) -> None:
    decision = stamped(folder, decision)
    heading = f"## {decision.timestamp.isoformat()} — {decision.ticket or 'unscoped'}"
    block = (
        f"{heading}\n"
        f"- **Conflict:** {decision.conflict}\n"
        f"- **Resolution:** {decision.resolution}\n"
        f"- **Reasoning:** {decision.reasoning}\n\n"
    )
    _DECISIONS.append(folder, decision, block=block)


def read_decisions(folder: ProjectFolder) -> list[DecisionRecord]:
    return _DECISIONS.read(folder)


class ProgressEntry(BaseModel):
    """One completed unit of work: ticket id, summary, and any deviations.

    `frozen_version` records which frozen spec snapshot the work was done
    against (T-330); `None` for entries recorded before this field existed.
    An upstream re-freeze invalidates completed-ness for a *different*
    frozen_version — see `resume_state(..., frozen_version=...)`."""

    timestamp: datetime
    ticket: str
    summary: str
    deviations: list[str] = []
    frozen_version: str | None = None
    increment: str | None = None
    rounds: int = 0
    # hash of the ticket or epic text the work was done for (PBH-38)
    basis: str | None = None


_PROGRESS = RecordList(
    ProgressEntry,
    lambda folder: folder.journal_progress_json,
    md_path=lambda folder: folder.journal_progress_md,
    heading="Progress",
)


@serialised
def record_progress(folder: ProjectFolder, entry: ProgressEntry) -> None:
    entry = stamped(folder, entry)
    deviations = "; ".join(entry.deviations) if entry.deviations else "none"
    block = (
        f"## {entry.ticket} — {entry.timestamp.isoformat()}\n"
        f"{entry.summary}\n\n"
        f"Deviations: {deviations}\n\n"
    )
    _PROGRESS.append(folder, entry, block=block)


def read_progress(folder: ProjectFolder) -> list[ProgressEntry]:
    return _PROGRESS.read(folder)
