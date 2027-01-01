"""The run log (`run.log`) and what the runs spent."""

import uuid
from datetime import datetime

from pydantic import BaseModel

from harness.core.session import current_session
from harness.folder import ProjectFolder
from harness.journal._store import serialised
from harness.journal.increments import stamped


class RunLogEntry(BaseModel):
    """One model/agent call: stage, provider/agent, model, prompt identity,
    token usage, estimated cost, wall time, and output artifact hashes.

    `event` is `None` for an ordinary adapter call. Synthetic bookkeeping
    entries (a stage's artifact hashes recorded after it finishes writing, or
    a budget-warning crossing) set it to a short label (e.g.
    `"stage_artifacts"`, `"budget_warning"`) and use zero/placeholder values
    for the fields that don't apply (T-310)."""

    timestamp: datetime
    stage: str
    provider_or_agent: str
    model: str
    prompt_template: str
    prompt_version: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    wall_time_s: float
    # the configured reasoning effort of the call (PBH-20), `None` when unset
    effort: str | None = None
    artifact_hashes: dict[str, str] = {}
    event: str | None = None
    increment: str | None = None
    # which run made the call (PBH-66); `None` in logs written before
    run: str | None = None
    # the parallel session (unit id) that made the call, `None` when sequential (PBH-10)
    session: str | None = None


# one CLI invocation = one budget = one run
_current_run: list[str] = []


def begin_run() -> str:
    """Every run-log entry written from now on belongs to a new run."""
    _current_run[:] = [uuid.uuid4().hex[:12]]
    return _current_run[0]


def latest_run(entries: list[RunLogEntry]) -> list[RunLogEntry] | None:
    """The entries of the run that made the last call, or `None` if the log
    does not say."""
    if not entries or entries[-1].run is None:
        return None
    return [entry for entry in entries if entry.run == entries[-1].run]


def _stamped(folder: ProjectFolder, entry: RunLogEntry) -> RunLogEntry:
    entry = stamped(folder, entry)
    if entry.run is None and _current_run:
        entry = entry.model_copy(update={"run": _current_run[0]})
    if entry.session is None:
        session = current_session.get()
        if session is not None:
            entry = entry.model_copy(update={"session": session})
    return entry


@serialised
def append_run_log(folder: ProjectFolder, entry: RunLogEntry) -> None:
    entry = _stamped(folder, entry)
    folder.append_text(folder.journal_run_log, entry.model_dump_json() + "\n")


def read_run_log(folder: ProjectFolder) -> list[RunLogEntry]:
    text = folder.read_text(folder.journal_run_log, required=False)
    if not text:
        return []
    lines = [line for line in text.splitlines() if line.strip()]
    if lines and not text.endswith("\n"):
        # the last line may be one a run is still writing
        try:
            RunLogEntry.model_validate_json(lines[-1])
        except ValueError:
            del lines[-1]
    return [RunLogEntry.model_validate_json(line) for line in lines]


def spend_total(entries: list[RunLogEntry]) -> float:
    """Sum of `estimated_cost_usd` across `entries` (T-560) — `0.0` for an
    empty/missing run.log, not an error."""
    return sum(entry.estimated_cost_usd for entry in entries)


def spend_by_stage(entries: list[RunLogEntry]) -> dict[str, float]:
    """Spend total grouped by `stage`, in first-seen order (T-560)."""
    totals: dict[str, float] = {}
    for entry in entries:
        totals[entry.stage] = totals.get(entry.stage, 0.0) + entry.estimated_cost_usd
    return totals
