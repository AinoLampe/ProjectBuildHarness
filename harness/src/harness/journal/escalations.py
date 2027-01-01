"""Runs that need the user, and the user's answers (T-530, T-660)."""

from collections.abc import Callable
from datetime import datetime
from typing import cast

from pydantic import BaseModel

from harness.contracts import Finding, OpenQuestion, Proposal
from harness.core.names import SUPERSEDED, ticket_of_unit
from harness.folder import ProjectFolder
from harness.journal._store import RecordList, build_record, serialised
from harness.journal.increments import active_increment, stamped
from harness.journal.rounds import archive_rounds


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


def _closed_by(escalation: EscalationRecord, chosen: Proposal | None) -> list[Finding]:
    # the final check numbers its findings anew each time, so the id alone
    # does not tell two of them apart
    closed = {(f.id, f.location, f.description): f for f in escalation.closed}
    if chosen is not None and chosen.action in CLOSING_ACTIONS:
        note = f"closed by the user: {chosen.title}"
        for finding in escalation.ledger:
            # failed checks and missing reports cannot be closed by anyone
            if finding.id in chosen.finding_ids and not finding.from_harness:
                closed[(finding.id, finding.location, finding.description)] = finding.model_copy(
                    update={"status": "declined_accepted", "note": note}
                )
    return list(closed.values())


def build_number(folder: ProjectFolder) -> int:
    """How often the increment's tickets were written anew or set up to be
    implemented again (`journal/build.json`, written by `completion`)."""
    return cast("int", build_record(folder).get("number", 0))


def set_aside_count(folder: ProjectFolder) -> int:
    """How often the increment's results were set aside (`journal/build.json`)."""
    return cast("int", build_record(folder).get("moves", 0))


_ESCALATIONS = RecordList(
    EscalationRecord,
    lambda folder: folder.journal_escalations_json,
    md_path=lambda folder: folder.journal_escalations_md,
    heading="Escalations",
)


@serialised
def record_escalation(
    folder: ProjectFolder, record: EscalationRecord, *, keep_closed: bool = True
) -> None:
    """`keep_closed=False`: the earlier closures were about code that is not
    part of this attempt, only the answers are taken over."""
    record = stamped(folder, record)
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
    _ESCALATIONS.append(folder, record, block=block)


def read_escalations(folder: ProjectFolder) -> list[EscalationRecord]:
    return _ESCALATIONS.read(folder)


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


def open_escalations(folder: ProjectFolder) -> list[EscalationRecord]:
    """Escalations still awaiting a human: the latest record per ticket (or
    the run-level one) when it carries no resolution."""
    latest: dict[str | None, EscalationRecord] = {}
    for record in current_escalations(folder):
        latest[record.ticket] = record
    return [r for r in latest.values() if r.resolution is None]


@serialised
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
        if record.build is not None or resolution.startswith(SUPERSEDED):
            continue
        if ticket is None:
            # run-level: only accepted differences of the final check count later
            if record.kind != "drift" or not (record.closed or record.answers):
                continue
            if FINAL_ACCEPTANCE_MARKER in done:
                continue
        elif ticket_of_unit(ticket) in done:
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


@serialised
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


@serialised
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


def answer_escalation(
    folder: ProjectFolder,
    ticket: str | None,
    now: datetime,
    *,
    answers: list[int | str] | None = None,
    choose: int | None = None,
    text: str = "",
) -> None:
    """Resolve the open escalation the way the user answered it: the answers to
    its questions, the number of a proposal, or a text of their own."""
    if answers is not None:
        answer_questions(folder, ticket, answers, now)
    elif choose is not None:
        choose_proposal(folder, ticket, choose, now)
    else:
        resolve_escalation(folder, ticket, text, now)
