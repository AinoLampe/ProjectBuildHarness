"""run.log (JSON-lines) + DECISIONS/PROGRESS markdown with JSON mirrors
(concept §10.5, §14). Timestamps are always supplied by the caller's injected
`Clock`; this module never reads the wall clock itself."""

import functools
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel

from harness.contracts import Finding, OpenQuestion, Proposal, ResolutionReport, ReviewFindings
from harness.core.ids import format_increment_id
from harness.core.session import current_session
from harness.folder import ProjectFolder, content_hash

# Parallel implementation sessions write the journal concurrently (PBH-7).
# Every writer below is a read-modify-write (or a multi-file update), so they
# all take this one re-entrant lock: no lost or interleaved entries. It is
# process-wide on purpose — journal writers of different project folders
# never run at the same time in practice, and a single lock cannot deadlock.
_JOURNAL_LOCK = threading.RLock()


def _serialised[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with _JOURNAL_LOCK:
            return function(*args, **kwargs)

    return wrapper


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


class DecisionRecord(BaseModel):
    """A conflict or ambiguity resolution (concept-wins precedence or an
    escalation), recorded for human audit and orchestrator reasoning."""

    timestamp: datetime
    ticket: str | None = None
    conflict: str
    resolution: str
    reasoning: str
    increment: str | None = None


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


class ResumeState(BaseModel):
    """Which declared units are already done vs. still outstanding."""

    completed: list[str]
    incomplete: list[str]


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
    paths = {
        "requirements": [
            folder.spec_requirements_normalised_md,
            folder.spec_requirements_normalised_json,
        ],
        "survey": [folder.spec_project_state_md, folder.spec_project_state_json],
        "concept": [
            folder.spec_concept_md,
            folder.spec_open_questions_md,
            folder.spec_phasing_yaml,
        ],
        "guidelines": [folder.spec_guidelines_md, folder.spec_checks_yaml],
        "tickets": sorted(folder.spec_tickets_dir.rglob("*")),
    }.get(stage, [])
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


@_serialised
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


def _stamped[T: (RunLogEntry, DecisionRecord, ProgressEntry, GateOutcome, EscalationRecord)](
    folder: ProjectFolder, record: T
) -> T:
    """Tag `record` with the active increment unless the caller already
    supplied one (T-620)."""
    stamped = (
        record
        if record.increment is not None
        else record.model_copy(update={"increment": active_increment(folder)})
    )
    if isinstance(stamped, RunLogEntry) and stamped.run is None and _current_run:
        stamped = stamped.model_copy(update={"run": _current_run[0]})
    if isinstance(stamped, RunLogEntry) and stamped.session is None:
        session = current_session.get()
        if session is not None:
            stamped = stamped.model_copy(update={"session": session})
    return stamped


@_serialised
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


@dataclass(frozen=True)
class TemplateStats:
    """Aggregate call count, token usage, and spend for one (template,
    version) pair — the primitive prompt A/B comparison is built on
    (T-560)."""

    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


def calls_by_template(entries: list[RunLogEntry]) -> dict[tuple[str, str], TemplateStats]:
    """Group `entries` by `(prompt_template, prompt_version)`, in first-seen
    order (T-560) — the same template used across two prompt versions
    produces two separate keys, so a caller can compare them directly."""
    grouped: dict[tuple[str, str], TemplateStats] = {}
    for entry in entries:
        key = (entry.prompt_template, entry.prompt_version)
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = TemplateStats(
                calls=1,
                input_tokens=entry.input_tokens,
                output_tokens=entry.output_tokens,
                cost_usd=entry.estimated_cost_usd,
            )
        else:
            grouped[key] = TemplateStats(
                calls=existing.calls + 1,
                input_tokens=existing.input_tokens + entry.input_tokens,
                output_tokens=existing.output_tokens + entry.output_tokens,
                cost_usd=existing.cost_usd + entry.estimated_cost_usd,
            )
    return grouped


@_serialised
def record_decision(folder: ProjectFolder, decision: DecisionRecord) -> None:
    decision = _stamped(folder, decision)
    decisions = read_decisions(folder)
    decisions.append(decision)
    folder.write_json_atomic(
        folder.journal_decisions_json, [d.model_dump(mode="json") for d in decisions]
    )

    heading = f"## {decision.timestamp.isoformat()} — {decision.ticket or 'unscoped'}"
    block = (
        f"{heading}\n"
        f"- **Conflict:** {decision.conflict}\n"
        f"- **Resolution:** {decision.resolution}\n"
        f"- **Reasoning:** {decision.reasoning}\n\n"
    )
    if not folder.journal_decisions_md.exists():
        folder.append_text(folder.journal_decisions_md, "# Decisions\n\n")
    folder.append_text(folder.journal_decisions_md, block)


def read_decisions(folder: ProjectFolder) -> list[DecisionRecord]:
    raw = folder.read_json(folder.journal_decisions_json, required=False)
    if not raw:
        return []
    return [DecisionRecord.model_validate(item) for item in raw]


@_serialised
def record_progress(folder: ProjectFolder, entry: ProgressEntry) -> None:
    entry = _stamped(folder, entry)
    entries = read_progress(folder)
    entries.append(entry)
    folder.write_json_atomic(
        folder.journal_progress_json, [e.model_dump(mode="json") for e in entries]
    )

    deviations = "; ".join(entry.deviations) if entry.deviations else "none"
    block = (
        f"## {entry.ticket} — {entry.timestamp.isoformat()}\n"
        f"{entry.summary}\n\n"
        f"Deviations: {deviations}\n\n"
    )
    if not folder.journal_progress_md.exists():
        folder.append_text(folder.journal_progress_md, "# Progress\n\n")
    folder.append_text(folder.journal_progress_md, block)


def read_progress(folder: ProjectFolder) -> list[ProgressEntry]:
    raw = folder.read_json(folder.journal_progress_json, required=False)
    if not raw:
        return []
    return [ProgressEntry.model_validate(item) for item in raw]


@_serialised
def record_gate_outcome(folder: ProjectFolder, outcome: GateOutcome) -> None:
    outcome = _stamped(folder, outcome)
    if outcome.files is None and not outcome.feedback_used:
        outcome = outcome.model_copy(update={"files": stage_files(folder, outcome.stage)})
    if outcome.decision != "reject":  # approved: seen
        set_edited_before_rerun(folder, outcome.stage, [])
    outcomes = read_gate_outcomes(folder)
    outcomes.append(outcome)
    folder.write_json_atomic(
        folder.journal_gates_json, [o.model_dump(mode="json") for o in outcomes]
    )

    block = (
        f"## {outcome.stage} — {outcome.timestamp.isoformat()}\n"
        f"Decision: {outcome.decision}\n"
        f"Artifact hash: {outcome.artifact_hash}\n"
        f"Feedback: {outcome.feedback or 'none'}"
        f"{' (used to generate the stage again)' if outcome.feedback_used else ''}\n\n"
    )
    if not folder.journal_gates_md.exists():
        folder.append_text(folder.journal_gates_md, "# Gates\n\n")
    folder.append_text(folder.journal_gates_md, block)


def read_gate_outcomes(folder: ProjectFolder) -> list[GateOutcome]:
    raw = folder.read_json(folder.journal_gates_json, required=False)
    if not raw:
        return []
    return [GateOutcome.model_validate(item) for item in raw]


def latest_gate_outcome(folder: ProjectFolder, stage: str) -> GateOutcome | None:
    """The most recent gate outcome recorded for `stage`, or `None` if the
    stage has never been gated."""
    matching = [o for o in read_gate_outcomes(folder) if o.stage == stage]
    return matching[-1] if matching else None


class EscalationRecord(BaseModel):
    """A run that cannot proceed without human input (T-530): retry-budget
    exhaustion, unresolved ambiguity, final-acceptance drift, or a budget
    halt. `ticket` is `None` for a run-level escalation (e.g. drift, which
    isn't about one ticket). Like `GateOutcome`, this is append-only:
    "resolving" an escalation appends a *new* record for the same
    `(kind, ticket)` with `resolution` filled in; `latest_escalation_for`
    always reflects the newest state."""

    timestamp: datetime
    kind: str
    ticket: str | None
    context: str
    resolution: str | None = None
    increment: str | None = None
    # the build (tickets) it was raised for, see `build_number` (PBH-46)
    build: int | None = None
    # the open findings ledger and numbered proposals (T-660)
    ledger: list[Finding] = []
    proposals: list[Proposal] = []
    # what the implementer asked, with proposed answers (PBH-94)
    questions: list[OpenQuestion] = []
    # the proposal the user picked, and every finding the user closed so far (PBH-45)
    chosen: Proposal | None = None
    closed: list[Finding] = []
    # the text and build of the unit's work the findings are about; closures
    # apply to that work only
    basis: str | None = None
    # the open findings of `ledger` go on into the rounds after the answer (PBH-74)
    carry_findings: bool = False
    # free answers given to differences of the final check so far (PBH-44)
    answers: list[str] = []


# the unit name under which the final check records its outcome
FINAL_ACCEPTANCE_MARKER = "__final_acceptance__"
# proposal actions that close the findings the proposal names
CLOSING_ACTIONS = ("accept_argument", "waive")
# findings about failed checks and missing reports cannot be closed by anyone
_UNCLOSABLE = ("F-OBJ-", "F-RPT-")


def _closed_by(escalation: EscalationRecord, chosen: Proposal | None) -> list[Finding]:
    # the final check numbers its findings anew each time, so the id alone
    # does not tell two of them apart
    closed = {(f.id, f.location, f.description): f for f in escalation.closed}
    if chosen is not None and chosen.action in CLOSING_ACTIONS:
        note = f"closed by the user: {chosen.title}"
        for finding in escalation.ledger:
            if finding.id in chosen.finding_ids and not finding.id.startswith(_UNCLOSABLE):
                closed[(finding.id, finding.location, finding.description)] = finding.model_copy(
                    update={"status": "declined_accepted", "note": note}
                )
    return list(closed.values())


def build_number(folder: ProjectFolder) -> int:
    """How often the increment's tickets were written anew or set up to be
    implemented again (`journal/build.json`, written by `completion`)."""
    raw = folder.read_json(folder.journal_dir / "build.json", required=False)
    return cast("dict[str, int]", raw).get("number", 0) if raw else 0


def set_aside_count(folder: ProjectFolder) -> int:
    """How often the increment's results were set aside (`journal/build.json`)."""
    raw = folder.read_json(folder.journal_dir / "build.json", required=False)
    return cast("dict[str, int]", raw).get("moves", 0) if raw else 0


@_serialised
def record_escalation(
    folder: ProjectFolder, record: EscalationRecord, *, keep_closed: bool = True
) -> None:
    """`keep_closed=False`: the earlier closures were about code that is not
    part of this attempt, only the answers are taken over."""
    record = _stamped(folder, record)
    if record.build is None:
        record = record.model_copy(update={"build": build_number(folder)})
    if record.resolution is None and not record.closed and not record.answers:
        previous = latest_escalation_for(folder, record.ticket)
        # nothing is taken over from a record that may be about other tickets
        if previous is not None and previous.build is not None and previous.basis == record.basis:
            # what the user closed stays closed through later escalations
            record = record.model_copy(
                update={
                    "closed": previous.closed if keep_closed else [],
                    "answers": previous.answers,
                }
            )
    records = read_escalations(folder)
    records.append(record)
    folder.write_json_atomic(
        folder.journal_escalations_json, [r.model_dump(mode="json") for r in records]
    )

    extras = ""
    if record.ledger:
        extras += "Open findings:\n" + "".join(f"- {f.render()}\n" for f in record.ledger) + "\n"
    if record.closed:
        extras += "Closed by the user:\n" + "".join(f"- {f.render()}\n" for f in record.closed)
        extras += "\n"
    if record.questions:
        extras += "Questions:\n"
        for number, question in enumerate(record.questions, start=1):
            extras += f"{number}. {question.question}\n"
            for choice, option in enumerate(question.ordered_options(), start=1):
                mark = " (recommended)" if option.recommended else ""
                extras += f"   {choice}) {option.text}{mark}\n"
        extras += "\n"
    if record.proposals:
        extras += "Proposals (pick one with `harness resolve --choose N`):\n" + "".join(
            f"{p.id}. {p.title}{' (recommended)' if p.recommended else ''} — {p.description}\n"
            for p in record.proposals
        )
        extras += "\n"
    block = (
        f"## {record.kind} — {record.ticket or 'run'} — {record.timestamp.isoformat()}\n"
        f"{record.context}\n\n"
        f"{extras}"
        f"Resolution: {record.resolution or '(open — use `harness resolve` to answer it)'}\n\n"
    )
    if not folder.journal_escalations_md.exists():
        folder.append_text(folder.journal_escalations_md, "# Escalations\n\n")
    folder.append_text(folder.journal_escalations_md, block)


def read_escalations(folder: ProjectFolder) -> list[EscalationRecord]:
    raw = folder.read_json(folder.journal_escalations_json, required=False)
    if not raw:
        return []
    return [EscalationRecord.model_validate(item) for item in raw]


def latest_escalation_for(folder: ProjectFolder, ticket: str | None) -> EscalationRecord | None:
    """The most recent escalation for `ticket` (or the most recent
    run-level escalation, if `ticket` is `None`) — `None` if there has
    never been one. Check `.resolution is None` to see if it's still open."""
    matching = [r for r in current_escalations(folder) if r.ticket == ticket]
    return matching[-1] if matching else None


def current_escalations(folder: ProjectFolder) -> list[EscalationRecord]:
    """The escalations of the active increment's current build. Older ones stay
    in the journal but are about tickets that no longer exist, even where the
    ids are the same (PBH-46)."""
    increment, build = active_increment(folder), build_number(folder)
    return [
        r
        for r in read_escalations(folder)
        if r.increment in (None, increment) and (r.build or 0) == build
    ]


@_serialised
def ask_old_answers_again(
    folder: ProjectFolder, now: datetime, *, done: set[str], basis: Callable[[str], str]
) -> None:
    """A record without a build number is from before PBH-46: it may be about
    other tickets with the same ids. Where it would still count, the question
    is asked again, so that no old answer is applied unseen (PBH-75). `done`
    are the units that need no further work, `basis` gives a unit's present
    one, so that the new answer applies to the present text only."""
    latest = {r.ticket: r for r in current_escalations(folder)}
    for ticket, record in latest.items():
        resolution = record.resolution or ""
        # a superseded merge record was never an answer and is never applied
        if record.build is not None or resolution.startswith("superseded"):
            continue
        if ticket is None:
            # run-level: only accepted differences of the final check count later
            if record.kind != "drift" or not (record.closed or record.answers):
                continue
            if FINAL_ACCEPTANCE_MARKER in done:
                continue
        elif ticket.removesuffix("::merge") in done:
            continue
        closed = "; ".join(f.render() for f in record.closed) or "nothing"
        earlier = (
            f"It was answered (answer: {record.resolution!r}; closed: {closed}); "
            "that answer is not applied. "
            if record.resolution is not None
            else ""
        )
        record_escalation(
            folder,
            EscalationRecord(
                timestamp=now,
                kind=record.kind,
                ticket=ticket,
                context=(
                    f"{record.context}\n\nThis was recorded before the harness noted which "
                    f"tickets an escalation is about. {earlier}If it is about the present "
                    f"{ticket or 'final check'}, answer it with `harness resolve`; if not, "
                    "answer that it no longer applies"
                ),
                ledger=record.ledger,
                proposals=record.proposals,
                questions=record.questions,
                basis=None if ticket is None else basis(ticket),
            ),
        )


@_serialised
def resolve_escalation(
    folder: ProjectFolder,
    ticket: str | None,
    answer: str,
    now: datetime,
    *,
    chosen: Proposal | None = None,
) -> None:
    """Answer the open escalation for `ticket` (`harness resolve`, T-530):
    appends a new record carrying the same `kind`/`context` with
    `resolution` filled in, so `latest_escalation_for` reports it as
    closed. Raises `ValueError` if there is no open escalation to answer —
    resolving nothing would silently do nothing useful."""
    open_escalation = latest_escalation_for(folder, ticket)
    if open_escalation is None or open_escalation.resolution is not None:
        raise ValueError(f"no open escalation for {ticket or 'the run'!r} to resolve")
    record_escalation(
        folder,
        EscalationRecord(
            timestamp=now,
            kind=open_escalation.kind,
            ticket=ticket,
            context=open_escalation.context,
            resolution=answer,
            ledger=open_escalation.ledger,
            proposals=open_escalation.proposals,
            questions=open_escalation.questions,
            chosen=chosen,
            closed=_closed_by(open_escalation, chosen),
            basis=open_escalation.basis,
            carry_findings=open_escalation.carry_findings,
            answers=[
                *open_escalation.answers,
                *([answer] if open_escalation.kind == "drift" and chosen is None else []),
            ],
        ),
    )
    if ticket is not None:
        archive_rounds(folder, ticket)  # a resolved unit restarts at round 1 (T-660)


@_serialised
def choose_proposal(folder: ProjectFolder, ticket: str | None, number: int, now: datetime) -> str:
    """Resolve the open escalation by picking proposal `number` (T-660);
    returns the recorded resolution text."""
    open_escalation = latest_escalation_for(folder, ticket)
    if open_escalation is None or open_escalation.resolution is not None:
        raise ValueError(f"no open escalation for {ticket or 'the run'!r} to resolve")
    chosen = next((p for p in open_escalation.proposals if p.id == number), None)
    if chosen is None:
        available = ", ".join(str(p.id) for p in open_escalation.proposals) or "none"
        raise ValueError(f"no proposal {number} on this escalation (available: {available})")
    answer = f"Chosen proposal {chosen.id}: {chosen.title} — {chosen.description}"
    resolve_escalation(folder, ticket, answer, now, chosen=chosen)
    return answer


def answer_questions(
    folder: ProjectFolder, ticket: str | None, answers: list[int | str], now: datetime
) -> str:
    """Resolve the open escalation by answering each of its questions, in order:
    a number picks a proposed answer as it is shown (the recommended one is 1),
    a text is an own answer (PBH-94). Returns the recorded resolution text."""
    open_escalation = latest_escalation_for(folder, ticket)
    if open_escalation is None or open_escalation.resolution is not None:
        raise ValueError(f"no open escalation for {ticket or 'the run'!r} to resolve")
    questions = open_escalation.questions
    if not questions:
        raise ValueError("this escalation has no questions to answer one by one")
    if len(answers) != len(questions):
        raise ValueError(f"answer each of the {len(questions)} question(s), in their order")
    lines: list[str] = []
    for number, (question, given) in enumerate(zip(questions, answers, strict=True), start=1):
        if isinstance(given, int):
            options = question.ordered_options()
            if not 1 <= given <= len(options):
                available = (
                    f"choose 1 to {len(options)}" if options else "it has no proposed answers"
                )
                raise ValueError(f"no proposed answer {given} to question {number}: {available}")
            option = options[given - 1]
            text = " — ".join(part for part in (option.text, option.consequence) if part)
        else:
            text = given.strip()
            if not text:
                raise ValueError(f"the answer to question {number} is empty")
        lines.append(f"Question: {question.question}\nAnswer: {text}")
    resolution = "\n".join(lines)
    resolve_escalation(folder, ticket, resolution, now)
    return resolution


class AcceptanceBaseline(BaseModel):
    """The first run of an epic's pending acceptance tests (T-670): they are
    written before the code, so a healthy baseline is red."""

    epic: str
    expected_red: bool
    output_tail: str = ""


def acceptance_baseline_path(folder: ProjectFolder, epic_id: str) -> Path:
    return folder.journal_epics_dir / epic_id / "acceptance-baseline.json"


@_serialised
def write_acceptance_baseline(folder: ProjectFolder, baseline: AcceptanceBaseline) -> None:
    folder.write_json_atomic(
        acceptance_baseline_path(folder, baseline.epic), baseline.model_dump(mode="json")
    )


def read_acceptance_baseline(folder: ProjectFolder, epic_id: str) -> AcceptanceBaseline | None:
    raw = folder.read_json(acceptance_baseline_path(folder, epic_id), required=False)
    return AcceptanceBaseline.model_validate(raw) if raw else None


class RoundRecord(BaseModel):
    """One persisted review round of a unit (T-660)."""

    round: int
    report: ResolutionReport | None = None
    findings: ReviewFindings


# What the tree looked like before the current round's implementer call, kept
# until the round is recorded (PBH-42): a round that is run again after a failed
# call still shows the reviewer everything that was changed for it.
_ROUND_BASELINE = "round-baseline.tmp"


def read_round_baseline(folder: ProjectFolder, unit_id: str) -> dict[str, tuple[int, int]] | None:
    path = folder.journal_unit_dir(unit_id) / _ROUND_BASELINE
    raw = folder.read_json(path, required=False)
    if raw is None:
        return None
    entries = cast("dict[str, list[int]]", raw)
    return {name: (mtime, size) for name, (mtime, size) in entries.items()}


def write_round_baseline(
    folder: ProjectFolder, unit_id: str, baseline: dict[str, tuple[int, int]]
) -> None:
    folder.write_json_atomic(folder.journal_unit_dir(unit_id) / _ROUND_BASELINE, baseline)


def clear_round_baseline(folder: ProjectFolder, unit_id: str) -> None:
    (folder.journal_unit_dir(unit_id) / _ROUND_BASELINE).unlink(missing_ok=True)


# The commit holding an escalated parallel unit's code (PBH-45).
_KEPT_CODE = "kept-code.json"


def read_kept_code(folder: ProjectFolder, unit_id: str) -> tuple[str, str] | None:
    """`(commit, decision key)` of the code kept for the unit, if any."""
    raw = folder.read_json(folder.journal_unit_dir(unit_id) / _KEPT_CODE, required=False)
    if raw is None:
        return None
    entry = cast("dict[str, str]", raw)
    return entry["commit"], entry["basis"]


def write_kept_code(folder: ProjectFolder, unit_id: str, commit: str, basis: str) -> None:
    folder.write_json_atomic(
        folder.journal_unit_dir(unit_id) / _KEPT_CODE, {"commit": commit, "basis": basis}
    )


def clear_kept_code(folder: ProjectFolder, unit_id: str) -> None:
    (folder.journal_unit_dir(unit_id) / _KEPT_CODE).unlink(missing_ok=True)


# the unit's latest round was made in a parallel session, not in the project
_IN_SESSION = "rounds-in-session"


def mark_session_rounds(folder: ProjectFolder, unit_id: str, in_session: bool) -> None:
    path = folder.journal_unit_dir(unit_id) / _IN_SESSION
    if in_session:
        folder.write_text(path, "the latest round was made in a parallel session\n")
    else:
        path.unlink(missing_ok=True)


def rounds_from_session(folder: ProjectFolder, unit_id: str) -> bool:
    return (folder.journal_unit_dir(unit_id) / _IN_SESSION).is_file()


_PENDING_MERGE = "pending-merge.json"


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
    raw = folder.read_json(folder.journal_unit_dir(unit_id) / _PENDING_MERGE, required=False)
    return None if raw is None else PendingMerge.model_validate(raw)


def write_pending_merge(folder: ProjectFolder, unit_id: str, pending: PendingMerge) -> None:
    folder.write_json_atomic(
        folder.journal_unit_dir(unit_id) / _PENDING_MERGE, pending.model_dump(mode="json")
    )


def clear_pending_merge(folder: ProjectFolder, unit_id: str) -> None:
    (folder.journal_unit_dir(unit_id) / _PENDING_MERGE).unlink(missing_ok=True)


@_serialised
def record_round(
    folder: ProjectFolder,
    unit_id: str,
    round_number: int,
    report: ResolutionReport | None,
    findings: ReviewFindings,
) -> None:
    """Persist a round: resolution (json + md) and review (json + md)."""
    paths = folder.journal_round_paths(unit_id, round_number)
    if report is not None:
        folder.write_json_atomic(paths.resolution_json, report.model_dump(mode="json"))
        folder.write_text(paths.resolution_md, report.render())
    else:
        folder.write_text(
            paths.resolution_md, "(no valid resolution report was produced this round)\n"
        )
    folder.write_json_atomic(paths.review_json, findings.model_dump(mode="json"))
    lines = [f"# Review round {round_number} — {findings.verdict}", "", findings.summary, ""]
    lines += [
        f"- {f.render()} [{f.status}]" + (f" ({f.note})" if f.note else "")
        for f in findings.findings
    ]
    folder.write_text(paths.review_md, "\n".join(lines) + "\n")


def read_rounds(folder: ProjectFolder, unit_id: str) -> list[RoundRecord]:
    """The unit's completed rounds, in order (a round counts once its
    review file exists)."""
    directory = folder.journal_unit_dir(unit_id)
    if not directory.is_dir():
        return []
    rounds: list[RoundRecord] = []
    for review_path in sorted(directory.glob("round-*-review.json")):
        number = int(review_path.name.split("-")[1])
        paths = folder.journal_round_paths(unit_id, number)
        findings = ReviewFindings.model_validate(folder.read_json(paths.review_json))
        raw_report = folder.read_json(paths.resolution_json, required=False)
        report = ResolutionReport.model_validate(raw_report) if raw_report else None
        rounds.append(RoundRecord(round=number, report=report, findings=findings))
    return rounds


def latest_round(folder: ProjectFolder, unit_id: str) -> RoundRecord | None:
    rounds = read_rounds(folder, unit_id)
    return rounds[-1] if rounds else None


def latest_archived_round(folder: ProjectFolder, unit_id: str) -> ReviewFindings | None:
    """The ledger of the newest archived round of `unit_id`, if any."""
    directory = folder.journal_unit_dir(unit_id)
    archives = sorted(
        directory.glob("archive-*"), key=lambda p: int(p.name.removeprefix("archive-"))
    )
    for archive in reversed(archives):
        reviews = sorted(
            archive.glob("round-*-review.json"), key=lambda p: int(p.name.split("-")[1])
        )
        if reviews:
            return ReviewFindings.model_validate(folder.read_json(reviews[-1]))
    return None


@_serialised
def archive_rounds(folder: ProjectFolder, unit_id: str) -> None:
    """Move the unit's round files into `archive-NN/` (never delete) so a
    resolved escalation restarts the unit at round 1 with a fresh cap."""
    directory = folder.journal_unit_dir(unit_id)
    clear_round_baseline(folder, unit_id)
    files = sorted(directory.glob("round-[0-9]*")) if directory.is_dir() else []
    if not files:
        return
    index = 1 + sum(1 for p in directory.glob("archive-*") if p.is_dir())
    target = directory / f"archive-{index:02d}"
    target.mkdir(parents=True, exist_ok=True)
    for path in files:
        path.rename(target / path.name)


def open_escalations(folder: ProjectFolder) -> list[EscalationRecord]:
    """Escalations still awaiting a human: the latest record per ticket (or
    the run-level one) when it carries no resolution."""
    latest: dict[str | None, EscalationRecord] = {}
    for record in current_escalations(folder):
        latest[record.ticket] = record
    return [r for r in latest.values() if r.resolution is None]


def resume_state(
    folder: ProjectFolder, all_units: list[str], *, frozen_version: str | None = None
) -> ResumeState:
    """Reconstruct resume state: which of `all_units` already have a
    `progress.json` entry, and which (in declared order) do not.

    When `frozen_version` is given, an entry only counts as done if it was
    recorded against that exact frozen version (T-330) — a progress entry
    left over from a since-invalidated spec must not be treated as
    completed. Entries with no recorded `frozen_version` (pre-T-330) count
    as done regardless, preserving old journals' resumability."""
    done = {
        entry.ticket
        for entry in read_progress(folder)
        if frozen_version is None
        or entry.frozen_version is None
        or entry.frozen_version == frozen_version
    }
    completed = [unit for unit in all_units if unit in done]
    incomplete = [unit for unit in all_units if unit not in done]
    return ResumeState(completed=completed, incomplete=incomplete)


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


@_serialised
def record_merge(folder: ProjectFolder, record: MergeRecord) -> None:
    record = record.model_copy(update={"increment": active_increment(folder)})
    merges = read_merges(folder)
    merges.append(record)
    folder.write_json_atomic(
        folder.journal_merges_json, [m.model_dump(mode="json") for m in merges]
    )


def read_merges(folder: ProjectFolder) -> list[MergeRecord]:
    raw = folder.read_json(folder.journal_merges_json, required=False)
    if not raw:
        return []
    return [MergeRecord.model_validate(item) for item in raw]


class SessionRecord(BaseModel):
    """One parallel session as `harness status` shows it (PBH-10)."""

    unit: str
    worktree: str
    state: Literal["running", "failed", "merged"]
    started: datetime


@_serialised
def update_session(folder: ProjectFolder, record: SessionRecord) -> None:
    """Insert or replace the session record of `record.unit`."""
    sessions = [s for s in read_sessions(folder) if s.unit != record.unit]
    sessions.append(record)
    folder.write_json_atomic(
        folder.journal_sessions_json, [s.model_dump(mode="json") for s in sessions]
    )


@_serialised
def clear_sessions(folder: ProjectFolder) -> None:
    folder.write_json_atomic(folder.journal_sessions_json, [])


def read_sessions(folder: ProjectFolder) -> list[SessionRecord]:
    raw = folder.read_json(folder.journal_sessions_json, required=False)
    if not raw:
        return []
    return [SessionRecord.model_validate(item) for item in raw]
