"""What the user decided at the gates, and what they are told before deciding."""

from datetime import datetime
from typing import cast

from pydantic import BaseModel

from harness.artifacts import stage_artifacts
from harness.folder import ProjectFolder, content_hash
from harness.journal._store import RecordList, serialised
from harness.journal.increments import stamped


class GateOutcome(BaseModel):
    """The result of applying a gate to one stage's artifact (T-320):
    which stage, what the user decided, a content hash of the artifact the
    decision applies to (so a later edit invalidates the recorded approval),
    and — for a rejection — the feedback that must drive regeneration."""

    timestamp: datetime
    stage: str
    decision: str
    artifact_hash: str
    feedback: str | None = None
    increment: str | None = None
    # the stage was generated again with this rejection's feedback (PBH-37)
    feedback_used: bool = False
    # what was rejected, to show what the new version changed (PBH-30)
    rejected_text: str | None = None
    # hashes of the stage's editable files when the decision was made (PBH-77)
    files: dict[str, str] | None = None


def stage_files(folder: ProjectFolder, stage: str) -> dict[str, str]:
    """A hash of every file of `stage`'s result that a user may edit, by its
    path in the project. Line ends do not count as a change."""
    artifacts = stage_artifacts(folder).get(stage)
    paths = artifacts.editable_files() if artifacts else []
    return {
        path.relative_to(folder.root).as_posix(): content_hash(path.read_bytes())
        for path in paths
        # not the editor's own files
        if path.is_file() and not path.name.startswith(".") and not path.name.endswith("~")
    }


_EDITED = "edited-before-rerun.json"


def edited_before_rerun(folder: ProjectFolder, stage: str) -> list[str]:
    """What the user is told before approving `stage`: files they had edited
    that an interrupted stage's new run moved aside (PBH-78)."""
    return _edited_notes(folder).get(stage, [])


def _edited_notes(folder: ProjectFolder) -> dict[str, list[str]]:
    raw = folder.read_json(folder.journal_dir / _EDITED, required=False)
    return cast("dict[str, list[str]]", raw) if raw else {}


def set_edited_before_rerun(folder: ProjectFolder, stage: str, notes: list[str]) -> None:
    noted = _edited_notes(folder)
    if notes:
        noted[stage] = notes
    elif noted.pop(stage, None) is None:
        return
    folder.write_json_atomic(folder.journal_dir / _EDITED, noted)


_GATES = RecordList(
    GateOutcome,
    lambda folder: folder.journal_gates_json,
    md_path=lambda folder: folder.journal_gates_md,
    heading="Gates",
)


@serialised
def record_gate_outcome(folder: ProjectFolder, outcome: GateOutcome) -> None:
    outcome = stamped(folder, outcome)
    if outcome.files is None and not outcome.feedback_used:
        outcome = outcome.model_copy(update={"files": stage_files(folder, outcome.stage)})
    if outcome.decision != "reject":  # approved: seen
        set_edited_before_rerun(folder, outcome.stage, [])
    block = (
        f"## {outcome.stage} — {outcome.timestamp.isoformat()}\n"
        f"Decision: {outcome.decision}\n"
        f"Artifact hash: {outcome.artifact_hash}\n"
        f"Feedback: {outcome.feedback or 'none'}"
        f"{' (used to generate the stage again)' if outcome.feedback_used else ''}\n\n"
    )
    _GATES.append(folder, outcome, block=block)


def read_gate_outcomes(folder: ProjectFolder) -> list[GateOutcome]:
    return _GATES.read(folder)


def latest_gate_outcome(folder: ProjectFolder, stage: str) -> GateOutcome | None:
    """The most recent gate outcome recorded for `stage`, or `None` if the
    stage has never been gated."""
    matching = [o for o in read_gate_outcomes(folder) if o.stage == stage]
    return matching[-1] if matching else None
