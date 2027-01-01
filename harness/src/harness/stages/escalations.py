"""The escalations of the review dialogue and what the user's answers to them
mean for a unit."""

import contextlib
from typing import NoReturn

from harness.completion import (
    write_rounds_basis,
)
from harness.contracts import (
    EscalationProposals,
    Finding,
    OpenQuestion,
    Proposal,
    ResolutionReport,
    ReviewFindings,
    parse_structured,
)
from harness.core.errors import AgentCallFailed, BudgetExceeded, EscalationRequired, StageError
from harness.core.names import SUPERSEDED, is_merge_unit, ticket_of_unit
from harness.journal import (
    CLOSING_ACTIONS,
    EscalationRecord,
    clear_kept_code,
    latest_archived_round,
    latest_escalation_for,
    latest_round,
    record_escalation,
    record_round,
)
from harness.prompts import render_prompt
from harness.stages.context import StageContext
from harness.stages.review import (
    GateResult,
    render_ledger,
)
from harness.stages.units import DialogueOutcome, DialogueUnit

# how a merge-resolver escalation the harness answers itself is marked


_FALLBACK_PROPOSALS = (
    (
        "Accept the implementer's arguments",
        "Close the listed findings in the implementer's favour; failed checks still have to pass.",
        "accept_argument",
    ),
    (
        "Waive the remaining findings",
        "Close the listed findings as waived; failed checks still have to pass.",
        "waive",
    ),
    (
        "Split the ticket",
        "Retry with the instruction to separate the contested part. The harness does not "
        "split the ticket itself.",
        "split_ticket",
    ),
    (
        "Retry with a different approach",
        "Restart the unit with a fresh cap and an explicit instruction to change approach.",
        "change_approach",
    ),
    (
        "Amend the acceptance criteria",
        "Retry with your clarification as a binding instruction. The harness does not change "
        "the ticket itself; edit the ticket file to change it.",
        "amend_criteria",
    ),
)


def _standard_proposals(finding_ids: list[str], *, only_closing: bool = False) -> list[Proposal]:
    """The proposals of an escalation that no inspector wrote; `only_closing`
    keeps those that close the findings, under their usual numbers."""
    return [
        Proposal(
            id=i,
            title=title,
            description=text,
            action=action,  # type: ignore[arg-type]  # fixed literals
            finding_ids=finding_ids,
            recommended=action == "change_approach",
        )
        for i, (title, text, action) in enumerate(_FALLBACK_PROPOSALS, 1)
        if not only_closing or action in CLOSING_ACTIONS
    ]


class Escalations:
    """What a unit stops for, and what the user decided about it."""

    def __init__(self, ctx: StageContext) -> None:
        self.ctx = ctx

    def ambiguity(
        self,
        unit: DialogueUnit,
        questions: list[OpenQuestion],
        prior: ReviewFindings | None,
        answered: EscalationRecord | None,
    ) -> None:
        asked = "; ".join(q.question for q in questions)
        context = f"the implementer raised open question(s) before review: {asked}"
        if prior is None and answered is not None and self.still_holds(unit.unit_id, answered):
            # asked in the first round after an answer: what was open still is
            prior = self.decided_findings(answered)
        unresolved = prior.unresolved() if prior else []
        record_escalation(
            self.ctx.folder,
            EscalationRecord(
                timestamp=self.ctx.clock.now(),
                kind="ambiguity",
                ticket=unit.unit_id,
                context=context,
                basis=self.ctx.decision_key(unit.unit_id),
                questions=questions,
                ledger=unresolved,
                carry_findings=bool(self.ctx.blocking(unresolved)),
            ),
        )
        choose = (
            " (or `--choose N`, once per question, for a proposed answer)"
            if all(q.options for q in questions)
            else ""
        )
        raise EscalationRequired(
            f"{unit.unit_id} raised open question(s); answer them with "
            f"`harness resolve --ticket {unit.unit_id} --answer ...`{choose} before running again: "
            + asked
        )

    def _proposals(
        self, unit: DialogueUnit, ledger: ReviewFindings, last_report: str
    ) -> list[Proposal]:
        if self.ctx.proposals_inspector is not None:
            prompt = render_prompt(
                "review_proposals",
                self.ctx.prompt_version,
                {
                    "ticket_text": unit.ticket_text,
                    "ledger": render_ledger(ledger),
                    "last_report": last_report or "(no report)",
                },
                template_dir=self.ctx.template_dir,
            )
            try:
                result = self.ctx.proposals_inspector.inspect(prompt)
                return parse_structured(result.summary, EscalationProposals).proposals
            except (AgentCallFailed, BudgetExceeded, StageError):
                pass  # the escalation is recorded with the standard proposals
        return _standard_proposals([f.id for f in ledger.unresolved()])

    def stop_for_unverifiable_findings(
        self,
        unit_id: str,
        kind: str,
        prior: ReviewFindings | None,
        escalation: EscalationRecord | None,
    ) -> None:
        """With the LLM review switched off nothing can verify a finding of an
        earlier round, so an open blocking one stops the unit until the user
        closes it (PBH-74). `prior` is the ledger the next round starts from;
        after an answer, which starts the rounds over, the escalated one."""
        if self.ctx.require_llm_review:
            return
        if prior is not None:
            findings = prior.findings
        elif self.still_holds(unit_id, escalation):
            assert escalation is not None
            findings = self.decided_ledger(escalation)
        else:
            return
        # findings about failed checks and reports are found out anew
        carried = [f for f in findings if f.is_unresolved and not f.from_harness]
        if not self.ctx.blocking(carried):
            if carried:
                self.ctx.notify(
                    f"{unit_id}: the LLM review is switched off; open finding(s) that do not "
                    f"block are left as they are: {'; '.join(f.render() for f in carried)}"
                )
            return
        context = (
            f"{unit_id}: implementation.review.require_llm_review is false, but {len(carried)} "
            "finding(s) of earlier review rounds are still open and nothing can verify them. "
            "Close them by picking a proposal, or set require_llm_review: true, answer this "
            "escalation and run again"
        )
        ids = [f.id for f in carried]
        self._forget_replaced_code(unit_id)
        record_escalation(
            self.ctx.folder,
            EscalationRecord(
                timestamp=self.ctx.clock.now(),
                kind=kind,
                ticket=unit_id,
                context=context,
                ledger=carried,
                proposals=_standard_proposals(ids, only_closing=True),
                basis=self.ctx.decision_key(unit_id),
                carry_findings=True,
            ),
            keep_closed=not self.ctx.restore_failed,
        )
        raise EscalationRequired(context)

    def still_holds(self, unit_id: str, escalation: EscalationRecord | None) -> bool:
        """Whether the findings of an answered escalation are still the unit's
        open ones: about the same work, and no later round has passed it."""
        if escalation is None or is_merge_unit(unit_id):
            return False
        if escalation.basis not in (None, self.ctx.decision_key(unit_id)):
            return False
        last = latest_archived_round(self.ctx.folder, unit_id)
        return last is None or last.verdict != "pass"

    def tell_of_dropped_findings(self, merge_unit: str) -> None:
        last = latest_round(self.ctx.folder, merge_unit)
        if self.ctx.require_llm_review or last is None or not last.findings.unresolved():
            return
        self.ctx.notify(
            f"{merge_unit}: the interrupted merge starts over; with the LLM review switched off "
            "these findings about it are not checked again: "
            + "; ".join(f.render() for f in last.findings.unresolved())
        )

    def stop_before_dropping_findings(self, ticket: str) -> None:
        """A parallel run starts an interrupted unit over, without the rounds.
        With the LLM review off their open findings would be gone for good, so
        they are escalated first (PBH-74)."""
        last = latest_round(self.ctx.folder, ticket)
        own = latest_escalation_for(self.ctx.folder, ticket)
        if last is None or (own is not None and own.resolution is None):
            return
        with contextlib.suppress(EscalationRequired):  # its worker raises it again
            try:
                self.stop_for_unverifiable_findings(ticket, "review_exhausted", last.findings, None)
            except EscalationRequired:
                # the newest work is gone with its session: an older kept
                # attempt must not be taken for it
                clear_kept_code(self.ctx.folder, ticket)
                raise

    def _forget_replaced_code(self, unit_id: str) -> None:
        """A session that did not start from the kept code is escalated: a later
        decision is about its attempt, also if it changed nothing. The older
        attempt's branch stays."""
        if self.ctx.work_root is not None and not self.ctx.code_restored:
            clear_kept_code(self.ctx.folder, unit_id)

    def decision_for(self, unit_id: str, own: EscalationRecord | None) -> EscalationRecord | None:
        """The answered escalation whose decision holds for `unit_id`: its own,
        or for resolving a ticket's merge, the ticket's."""
        answer = own.resolution if own is not None else None
        if answer is not None and not answer.startswith(f"{SUPERSEDED}:"):
            return own
        if not is_merge_unit(unit_id):
            return None
        ticket = latest_escalation_for(self.ctx.folder, ticket_of_unit(unit_id))
        return ticket if ticket is not None and ticket.resolution is not None else None

    def closed_findings(self, escalation: EscalationRecord | None) -> dict[str, Finding]:
        """What the user closed, if the work it was about is still the same: a
        changed or rebuilt unit starts with nothing closed."""
        if escalation is None or escalation.ticket is None:
            return {}
        if escalation.basis not in (None, self.ctx.decision_key(escalation.ticket)):
            return {}
        return {f.id: f for f in escalation.closed}

    def apply_closed(
        self, ledger: ReviewFindings, gate: GateResult, closed: dict[str, Finding]
    ) -> tuple[ReviewFindings, bool]:
        """What the user closed stays closed, whatever the reviewer says (PBH-45).
        Returns the ledger and whether the gate passed."""
        reopened = [f for f in ledger.unresolved() if f.id in closed]
        if not reopened:
            return ledger, gate.passed
        ledger = ledger.model_copy(
            update={"findings": [closed.get(f.id, f) for f in ledger.findings]}
        )
        if not gate.objective.all_passed or self.ctx.blocking(ledger.findings):
            return ledger, gate.passed
        return ledger.model_copy(update={"verdict": "pass"}), True

    def decided_findings(self, escalation: EscalationRecord) -> ReviewFindings:
        """The ledger a unit goes on from after the user's decision."""
        return ReviewFindings(
            round=0, verdict="changes_requested", findings=self.decided_ledger(escalation)
        )

    @staticmethod
    def decided_ledger(escalation: EscalationRecord) -> list[Finding]:
        """The escalated findings with the user's closures applied, without the
        harness's own, which are found out anew."""
        findings = {f.id: f for f in escalation.ledger}
        findings.update({f.id: f for f in escalation.closed})
        return [f for f in findings.values() if not f.from_harness]

    def settles(self, escalation: EscalationRecord) -> bool:
        """Whether the user's decision leaves nothing for another round: it
        closed findings and no blocking one is left. Not in a parallel session,
        whose worktree starts again without the escalated code."""
        chosen = escalation.chosen
        return (
            (self.ctx.work_root is None or self.ctx.code_restored)
            and escalation.ticket not in self.ctx.code_elsewhere
            and bool(self.closed_findings(escalation))
            and chosen is not None
            and chosen.action in CLOSING_ACTIONS
            and any(f.id in chosen.finding_ids for f in escalation.closed)
            and not self.ctx.blocking(self.decided_ledger(escalation))
        )

    def finish_on_decision(
        self, unit: DialogueUnit, escalation: EscalationRecord
    ) -> DialogueOutcome | None:
        """Finish the unit without another round, if the checks pass."""
        if unit.checks_pass is None or not unit.checks_pass():
            return None
        summary = f"finished on the user's decision: {escalation.resolution}"
        ledger = ReviewFindings(
            round=1, verdict="pass", findings=self.decided_ledger(escalation), summary=summary
        )
        if unit.unit_id in self.ctx.bases:
            write_rounds_basis(self.ctx.folder, unit.unit_id, self.ctx.bases[unit.unit_id])
        record_round(self.ctx.folder, unit.unit_id, 1, None, ledger)
        return DialogueOutcome(None, summary, 1)

    def exhausted(
        self,
        unit: DialogueUnit,
        prior: ReviewFindings,
        previous_report: ResolutionReport | None,
        closed: dict[str, Finding],
    ) -> NoReturn:
        """The unit did not pass within the allowed rounds: escalate it."""
        proposals = self._proposals(
            unit, prior, previous_report.render() if previous_report else ""
        )
        # before the record: a kill in between must not leave a new question
        # with the replaced code behind it
        self._forget_replaced_code(unit.unit_id)
        record_escalation(
            self.ctx.folder,
            EscalationRecord(
                timestamp=self.ctx.clock.now(),
                kind=unit.escalation_kind,
                ticket=unit.unit_id,
                context=(
                    f"{unit.unit_id} did not pass review within {self.ctx.max_review_rounds} "
                    f"round(s); {len(prior.unresolved())} unresolved finding(s)"
                ),
                ledger=prior.unresolved(),
                proposals=proposals,
                closed=list(closed.values()),
                basis=self.ctx.decision_key(unit.unit_id),
            ),
            keep_closed=not self.ctx.restore_failed,
        )
        raise EscalationRequired(
            f"{unit.unit_id} failed review after {self.ctx.max_review_rounds} round(s); escalating "
            f"to the user. Unresolved: {[f.render() for f in prior.unresolved()]}. "
            "Pick a proposal with `harness resolve --choose N`."
        )
