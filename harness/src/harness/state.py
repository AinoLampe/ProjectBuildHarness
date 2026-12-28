"""Where a project stands, as data (PBH-30): `harness status` prints it and
the UI shows it. It only reads, also while a run is writing."""

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from harness.completion import approval_state
from harness.config import HarnessConfig
from harness.contracts import CheckCommands
from harness.core.errors import DagCycleError, DagReferenceError, StageError
from harness.drift import is_open, latest_drift
from harness.folder import ProjectFolder
from harness.freeze import latest_version
from harness.journal import (
    DecisionRecord,
    EscalationRecord,
    IncrementRecord,
    MergeRecord,
    ProgressEntry,
    RoundRecord,
    RunLogEntry,
    SessionRecord,
    latest_run,
    open_escalations,
    read_decisions,
    read_increment,
    read_merges,
    read_progress,
    read_rounds,
    read_run_log,
    read_sessions,
    spend_by_stage,
    spend_total,
)
from harness.stages.implement import (
    FINAL_ACCEPTANCE_MARKER,
    acceptance_unit_id,
    close_unit_id,
    current_unit_bases,
    parse_epic_file,
    parse_ticket_file,
    plan_parallel_batches,
)
from harness.stages.requirements import parse_ambiguity_lines, parse_requirement_lines
from harness.stages.survey import is_greenfield, read_survey_mode

# the stages with an approval, in the order a run takes them
GATE_STAGES = ("requirements", "survey", "concept", "guidelines", "tickets")
SURVEY_NOT_NEEDED = "not needed (greenfield)"


@dataclass(frozen=True)
class RequirementsState:
    total: int
    by_priority: dict[str, int]
    ambiguities: list[str]


@dataclass(frozen=True)
class EpicState:
    id: str
    ticket_ids: list[str]
    done: int
    pending: int
    acceptance: str  # disabled, pending, written or activated
    gate: str  # passed, escalated or pending


@dataclass(frozen=True)
class UnitState:
    """A unit in review: it has rounds and no progress entry yet."""

    id: str
    rounds: int
    open_findings: int
    declined_rejected: int


@dataclass(frozen=True)
class SessionState:
    session: SessionRecord
    rounds: int


@dataclass(frozen=True)
class ProjectState:
    increment: IncrementRecord | None
    archived_increments: list[str]
    survey_mode: str | None
    frozen_version: str | None
    requirements: RequirementsState | None  # None: not normalised yet
    checks: str | None  # None: none declared
    approvals: dict[str, str]
    implementation: str
    epics: list[EpicState]
    batches: list[tuple[str, list[list[str]]]]
    sessions: list[SessionState]
    merges: list[MergeRecord]
    run_log: list[RunLogEntry]
    spend_latest: float | None  # None: unknown or no run
    spend_total: float
    spend_by_stage: dict[str, float]
    progress: list[ProgressEntry]
    units_in_review: list[UnitState]
    decisions: list[DecisionRecord]
    escalations: list[EscalationRecord] = field(default_factory=list[EscalationRecord])


def gate_artifacts(folder: ProjectFolder) -> dict[str, Path]:
    """The file that is approved, per stage of `GATE_STAGES`."""
    return {
        "requirements": folder.spec_requirements_normalised_md,
        "survey": folder.spec_project_state_md,
        "concept": folder.spec_concept_md,
        "guidelines": folder.spec_guidelines_md,
        "tickets": folder.spec_tickets_dir / "000-overview.md",
    }


def read_state(folder: ProjectFolder, config: HarnessConfig) -> ProjectState:
    progress = read_progress(folder)
    run_log = read_run_log(folder)
    latest = latest_run(run_log) if run_log else None
    done_ids = {entry.ticket for entry in progress}
    units = _units_in_review(folder, done_ids)
    archived = (
        sorted(p.name for p in folder.spec_history_dir.iterdir() if p.is_dir())
        if folder.spec_history_dir.is_dir()
        else []
    )
    sessions = [
        SessionState(session, len(read_rounds(folder, session.unit)))
        for session in read_sessions(folder)
    ]
    merges = read_merges(folder)
    parallel = config.implementation.parallel_active or sessions or merges
    return ProjectState(
        increment=read_increment(folder),
        archived_increments=archived,
        survey_mode=read_survey_mode(folder),
        frozen_version=latest_version(folder),
        requirements=_requirements(folder),
        checks=_checks(folder),
        approvals={stage: _approval(folder, config, stage) for stage in GATE_STAGES},
        implementation=_implementation(folder, progress, units),
        epics=_epics(folder, done_ids, config.implementation.epics.acceptance_tests),
        batches=_batches(folder) if parallel else [],
        sessions=sessions,
        merges=merges,
        run_log=run_log,
        spend_latest=None if latest is None else spend_total(latest),
        spend_total=spend_total(run_log),
        spend_by_stage=spend_by_stage(run_log),
        progress=progress,
        units_in_review=units,
        decisions=read_decisions(folder),
        escalations=open_escalations(folder),
    )


def _approval(folder: ProjectFolder, config: HarnessConfig, stage: str) -> str:
    state = approval_state(folder, stage, gate_artifacts(folder)[stage])
    if stage != "survey" or state == "reject":
        return state
    mode = read_survey_mode(folder)
    if mode is None:  # not surveyed yet: what the survey will find
        mode = config.project.mode
        if mode == "auto":
            mode = "greenfield" if is_greenfield(folder.root) else "existing"
    # a run passes the survey of a greenfield folder without asking (T-610)
    return SURVEY_NOT_NEEDED if mode == "greenfield" else state


def _implementation(
    folder: ProjectFolder, progress: list[ProgressEntry], units: list[UnitState]
) -> str:
    """Not started, in progress or finished, counting tickets only: epic gates
    and the final check are no tickets (PBH-66)."""
    latest = {entry.ticket: entry for entry in progress}
    try:
        bases, plain = current_unit_bases(folder)
    except (StageError, ValueError) as exc:
        return f"unknown ({exc})"

    def counts(unit: str) -> bool:
        entry = latest.get(unit)
        return entry is not None and entry.basis in (None, bases.get(unit), plain.get(unit))

    tickets = [unit for unit in bases if unit.startswith("T-")]
    done = sum(1 for unit in tickets if counts(unit))
    final = latest.get(FINAL_ACCEPTANCE_MARKER)
    drift = latest_drift(folder)
    # a later difference, or an older journal's record without a round
    contested = (
        drift is not None
        and final is not None
        and (drift.timestamp > final.timestamp or final.rounds == 0)
    )
    if (
        done == len(tickets)
        and counts(FINAL_ACCEPTANCE_MARKER)
        and not is_open(drift)
        and not contested
    ):
        state = "finished"
    elif progress or units:
        state = "in progress"
    else:
        state = "not started"
    return f"{state} ({done} of {len(tickets)} tickets)"


def _checks(folder: ProjectFolder) -> str | None:
    """The declared check commands on one line (T-700)."""
    text = folder.read_text(folder.spec_checks_yaml, required=False)
    if text is None:
        return None
    try:
        checks = CheckCommands.model_validate(yaml.safe_load(text))
    except (yaml.YAMLError, ValueError):
        return "(spec/checks.yaml is invalid)"
    return checks.summary()


def _requirements(folder: ProjectFolder) -> RequirementsState | None:
    """The normalised requirements (T-680): count by priority and the
    flagged ambiguities."""
    text = folder.read_text(folder.spec_requirements_normalised_md, required=False)
    if text is None:
        return None
    lines = parse_requirement_lines(text)
    by_priority = {
        p: sum(1 for ln in lines if ln.priority == p) for p in ("must", "should", "could")
    }
    return RequirementsState(len(lines), by_priority, parse_ambiguity_lines(text))


def _epics(folder: ProjectFolder, done_ids: set[str], acceptance: bool) -> list[EpicState]:
    """Per epic (T-640, T-670): its acceptance-test unit, tickets and gate."""
    if not folder.spec_tickets_epics_dir.is_dir():
        return []
    try:
        epics = [
            parse_epic_file(p, folder.read_text(p) or "")
            for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
        ]
    except (StageError, ValueError):  # half-written by a run, or broken by hand
        return []
    if not epics:
        return []
    escalated = {e.ticket for e in open_escalations(folder)}
    states: list[EpicState] = []
    for epic in epics:
        done = sum(1 for tid in epic.ticket_ids if tid in done_ids)
        if not acceptance:
            tests = "disabled"
        elif acceptance_unit_id(epic.id) not in done_ids:
            tests = "pending"
        elif folder.tests_e2e_dir(epic.id).is_dir():
            tests = "activated"
        else:
            tests = "written"
        if close_unit_id(epic.id) in done_ids:
            gate = "passed"
        elif close_unit_id(epic.id) in escalated:
            gate = "escalated"
        else:
            gate = "pending"
        states.append(
            EpicState(
                epic.id, list(epic.ticket_ids), done, len(epic.ticket_ids) - done, tests, gate
            )
        )
    return states


def _batches(folder: ProjectFolder) -> list[tuple[str, list[list[str]]]]:
    if not (folder.spec_tickets_dir.is_dir() and folder.spec_tickets_epics_dir.is_dir()):
        return []
    try:
        specs = [
            parse_ticket_file(p, folder.read_text(p) or "")
            for p in sorted(folder.spec_tickets_dir.glob("*.md"))
            if p.name != "000-overview.md"
        ]
        epics = [
            parse_epic_file(p, folder.read_text(p) or "")
            for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
        ]
        return plan_parallel_batches(specs, epics)
    except (StageError, DagCycleError, DagReferenceError, ValueError):
        return []


def _units_in_review(folder: ProjectFolder, done: set[str]) -> list[UnitState]:
    candidates: list[str] = []
    if folder.journal_tickets_dir.is_dir():
        candidates += sorted(p.name for p in folder.journal_tickets_dir.iterdir() if p.is_dir())
    if folder.journal_epics_dir.is_dir():
        for epic_dir in sorted(p for p in folder.journal_epics_dir.iterdir() if p.is_dir()):
            candidates += [
                f"{epic_dir.name}::{p.name}" for p in sorted(epic_dir.iterdir()) if p.is_dir()
            ]
    units: list[UnitState] = []
    for unit_id in candidates:
        if unit_id in done:
            continue
        try:
            rounds: list[RoundRecord] = read_rounds(folder, unit_id)
        except ValueError:  # a review file that is being written
            continue
        if rounds:
            findings = rounds[-1].findings.findings
            units.append(
                UnitState(
                    unit_id,
                    len(rounds),
                    sum(1 for f in findings if f.status == "open"),
                    sum(1 for f in findings if f.status == "declined_rejected"),
                )
            )
    return units
