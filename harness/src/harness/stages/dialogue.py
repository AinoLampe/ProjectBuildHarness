"""The bounded implementer <-> reviewer rounds of one unit."""

from dataclasses import dataclass
from pathlib import Path

from harness.adapters.coding import AgentResult, CodingAgentAdapter
from harness.build_plan import TicketSpec
from harness.completion import (
    write_rounds_basis,
)
from harness.contracts import (
    Finding,
    ResolutionReport,
    ReviewFindings,
    parse_structured,
)
from harness.core.errors import AgentCallFailed, EscalationRequired, StageError
from harness.journal import (
    DecisionRecord,
    EscalationRecord,
    clear_kept_code,
    clear_round_baseline,
    latest_escalation_for,
    latest_round,
    mark_session_rounds,
    read_round_baseline,
    read_rounds,
    record_decision,
    record_round,
    write_round_baseline,
)
from harness.protected import Protected, guard_dir
from harness.stages.context import StageContext
from harness.stages.escalations import Escalations
from harness.stages.review import (
    GateResult,
    render_ledger,
    report_finding,
)
from harness.stages.units import DialogueOutcome, DialogueUnit, RoundContext
from harness.tree import diff_changed_paths, snapshot_tree
from harness.workspace import (
    unit_slug,
)


def _tamper_finding(changed: list[str]) -> Finding:
    """PBH-54: the implementer wrote where only the harness and the user may."""
    return Finding(
        id="F-OBJ-H1",
        severity="blocker",
        category="other",
        location=", ".join(changed[:10]),
        description=(
            f"the implementer changed {len(changed)} file(s) of the harness; the changes were "
            "undone (copies are under journal/reverted/)"
        ),
        required_action=(
            "do not write to the harness's files in spec/, to journal/, the config or the "
            "requirements"
        ),
    )


def _without_objective(ledger: ReviewFindings | None) -> ReviewFindings | None:
    """Drop the harness's own `F-OBJ-*` and `F-RPT-*` findings: they are
    created anew from the checks and report of each round, never carried over."""
    if ledger is None:
        return None
    kept = [f for f in ledger.findings if not f.from_harness]
    return ledger.model_copy(update={"findings": kept})


def _render_open(ledger: ReviewFindings | None) -> str:
    """The ledger's unresolved findings, as a prompt shows them."""
    return render_ledger(
        ledger.model_copy(update={"findings": ledger.unresolved()}) if ledger else None
    )


def _parse_report(
    summary: str, round_number: int, prior: ReviewFindings | None
) -> ResolutionReport | None:
    try:
        report = parse_structured(summary, ResolutionReport).model_copy(
            update={"round": round_number}
        )
        return report.validate_against(prior)
    except StageError:
        return None  # no re-ask process for agent output (000-overview §6)


def _ledger_of_round(
    gate: GateResult,
    round_number: int,
    prior: ReviewFindings | None,
    for_review: ReviewFindings | None,
    missing: list[Finding],
) -> ReviewFindings:
    """The gate's ledger, with what it does not carry itself."""
    ledger = gate.findings or ReviewFindings(
        round=round_number, verdict="pass" if gate.passed else "changes_requested"
    )
    if gate.llm_verdict is None and prior is not None and not gate.passed:
        # objective red, no reviewer turn: keep the prior findings and
        # attach the fresh synthetic F-OBJ blockers
        kept = _without_objective(for_review)
        return ledger.model_copy(
            update={"findings": [*(kept.findings if kept else []), *ledger.findings]}
        )
    if missing and not any(f.id == missing[0].id for f in ledger.findings):
        return ledger.model_copy(update={"findings": [*ledger.findings, *missing]})
    return ledger


@dataclass
class _Dialogue:
    """A unit's rounds so far."""

    unit: DialogueUnit
    escalation: EscalationRecord | None
    # what the user closed
    closed: dict[str, Finding]
    prior: ReviewFindings | None
    previous_report: ResolutionReport | None = None
    round_number: int = 1
    carried_note: str = ""

    @property
    def human_resolution(self) -> str | None:
        return self.escalation.resolution if self.escalation is not None else None


@dataclass(frozen=True)
class _Made:
    """What the implementer call of a round produced."""

    summary: str
    changed: list[Path]
    # files of the harness it changed, since undone
    tampered: list[str]


class ReviewDialogue:
    """Runs the rounds of a unit until it passes or is escalated."""

    def __init__(self, ctx: StageContext) -> None:
        self.ctx = ctx
        self.escalations = Escalations(ctx)

    def implement_ticket(self, adapter: CodingAgentAdapter, spec: TicketSpec) -> DialogueOutcome:
        escalation = latest_escalation_for(self.ctx.folder, spec.id)
        resolution = escalation.resolution if escalation is not None else None
        return self.run(adapter, self.ctx.ticket_unit(spec, resolution))

    def run(self, adapter: CodingAgentAdapter, unit: DialogueUnit) -> DialogueOutcome:
        """Bounded implementer <-> reviewer rounds for one unit (concept
        §10.3-§10.4): fresh IA and RA processes every round, the round
        artifacts under `journal/` as the memory; crash-resumable."""
        state = self._start(unit)
        if isinstance(state, DialogueOutcome):
            return state
        self.escalations.stop_for_unverifiable_findings(
            unit.unit_id, unit.escalation_kind, state.prior, state.escalation
        )
        while state.round_number <= self.ctx.max_review_rounds:
            outcome = self._round(adapter, state)
            if outcome is not None:
                return outcome
        assert state.prior is not None
        self.escalations.exhausted(unit, state.prior, state.previous_report, state.closed)

    def _answered_escalation(self, unit: DialogueUnit) -> EscalationRecord | None:
        """The answered escalation that holds for the unit; stops on an open one."""
        escalation = latest_escalation_for(self.ctx.folder, unit.unit_id)
        if escalation is not None and escalation.resolution is None:
            # T-530: never silently re-attempt a unit with an unresolved escalation
            raise EscalationRequired(
                f"{unit.unit_id} has an open escalation from a previous run; resolve it with "
                f"`harness resolve --ticket {unit.unit_id} --answer ...` (or `--choose N`) "
                f"before running again: {escalation.context}"
            )
        return self.escalations.decision_for(unit.unit_id, escalation)

    def _start(self, unit: DialogueUnit) -> _Dialogue | DialogueOutcome:
        """Where the unit's rounds begin: fresh, after the user's answer or
        where they were interrupted; the outcome if no round is left to do."""
        escalation = self._answered_escalation(unit)
        closed = {} if self.ctx.restore_failed else self.escalations.closed_findings(escalation)
        state = _Dialogue(unit, escalation, closed, prior=unit.initial_ledger)
        if state.prior is None and closed and escalation is not None:
            state.prior = self.escalations.decided_findings(escalation)
        if (
            unit.initial_ledger is None  # else a first check has judged them already
            and escalation is not None
            and escalation.carry_findings
            and self.escalations.still_holds(unit.unit_id, escalation)
        ):
            state.prior = self.escalations.decided_findings(escalation)
            state.carried_note = "\n\n## Open findings of earlier review rounds\n" + _render_open(
                state.prior
            )
        if read_rounds(self.ctx.folder, unit.unit_id):
            last = latest_round(self.ctx.folder, unit.unit_id)
            assert last is not None
            state.prior, state.previous_report = last.findings, last.report
            state.round_number = last.round + 1
            if last.findings.verdict == "pass":
                summary = last.report.summary if last.report else last.findings.summary
                return DialogueOutcome(last.report, summary, last.round)
        elif escalation is not None and self.escalations.settles(escalation):
            finished = self.escalations.finish_on_decision(unit, escalation)
            if finished is not None:
                return finished
        return state

    def _round(self, adapter: CodingAgentAdapter, state: _Dialogue) -> DialogueOutcome | None:
        """One implementer round and its review; the outcome if the unit passed."""
        unit, round_number = state.unit, state.round_number
        made = self._implement(adapter, state)
        report = _parse_report(made.summary, round_number, state.prior)
        if report is not None:
            self._note_report(state, report)
        ledger, passed = self._review(state, report, made.changed)
        if made.tampered:
            passed = False
            ledger = ledger.model_copy(
                update={
                    "verdict": "changes_requested",
                    "findings": [*ledger.findings, _tamper_finding(made.tampered)],
                }
            )
        self._record_round(unit.unit_id, round_number, report, ledger)
        if passed and ledger.verdict == "pass":
            summary = (report.summary if report else "") or made.summary
            return DialogueOutcome(report, summary, round_number)
        state.prior, state.previous_report = ledger, report
        state.round_number += 1
        return None

    def _prompt(self, state: _Dialogue) -> str:
        if state.round_number == 1:
            prompt = state.unit.first_prompt + state.carried_note
        else:
            prompt = state.unit.round_prompt(
                RoundContext(
                    round_number=state.round_number,
                    max_rounds=self.ctx.max_review_rounds,
                    ledger=_render_open(state.prior),
                    previous_report=(
                        state.previous_report.render() if state.previous_report else "(none)"
                    ),
                    human_resolution=state.human_resolution,
                )
            )
        if self.ctx.work_root is not None:
            # the prompt names project paths (frozen spec, epic file);
            # point them at this session's checkout of the same files
            prompt = prompt.replace(str(self.ctx.folder.root), str(self.ctx.work_root))
        return prompt

    def _implement(self, adapter: CodingAgentAdapter, state: _Dialogue) -> _Made:
        """The implementer's part of a round."""
        unit = state.unit
        prompt = self._prompt(state)
        workdir = self.ctx.work_root or self.ctx.folder.root
        watched = unit.watch_dir or workdir
        before = self._round_baseline(unit.unit_id, watched)
        result, tampered = self._guarded_call(adapter, unit, workdir, prompt, state.round_number)
        if not result.success:
            # PBH-42: a failed call is not a piece of work to review
            raise AgentCallFailed(f"{unit.unit_id}: the implementer call failed: {result.summary}")
        changed = diff_changed_paths(before, snapshot_tree(watched))
        return _Made(result.summary, changed, tampered)

    def _note_report(self, state: _Dialogue, report: ResolutionReport) -> None:
        """Journal the report's decisions; stop if it raises open questions."""
        for decision in report.decisions:
            record_decision(
                self.ctx.folder,
                DecisionRecord(
                    timestamp=self.ctx.clock.now(),
                    ticket=state.unit.unit_id,
                    conflict=decision.conflict,
                    resolution=decision.resolution,
                    reasoning=decision.reasoning,
                ),
            )
        if report.open_questions:
            self.escalations.ambiguity(
                state.unit, report.open_questions, state.prior, state.escalation
            )

    def _review(
        self, state: _Dialogue, report: ResolutionReport | None, changed: list[Path]
    ) -> tuple[ReviewFindings, bool]:
        """Gate the round's work; the ledger to record and whether it passed."""
        prior, round_number = state.prior, state.round_number
        for_review = _without_objective(prior)
        missing: list[Finding] = []
        if report is None:
            missing = [
                report_finding(
                    round_number,
                    "the implementer produced no valid ResolutionReport this round",
                )
            ]
            for_review = (
                for_review or ReviewFindings(round=round_number - 1, verdict="changes_requested")
            ).model_copy(
                update={"findings": [*(for_review.findings if for_review else []), *missing]}
            )
        gate = state.unit.review(
            round_number,
            for_review,
            report.render() if report else "(no report)",
            changed,
            state.human_resolution,
        )
        ledger = _ledger_of_round(gate, round_number, prior, for_review, missing)
        ledger, passed = self.escalations.apply_closed(
            ledger.model_copy(update={"round": round_number}), gate, state.closed
        )
        if not self.ctx.require_llm_review and prior is not None:
            # no reviewer says anything about them: open ones that do not
            # block stay in the ledger (PBH-74)
            listed = {f.id for f in ledger.findings}
            left = [f for f in prior.unresolved() if f.id not in listed and not f.from_harness]
            ledger = ledger.model_copy(update={"findings": [*left, *ledger.findings]})
        return ledger.validate_verdict(self.ctx.blocking_severities), passed

    def _record_round(
        self,
        unit_id: str,
        round_number: int,
        report: ResolutionReport | None,
        ledger: ReviewFindings,
    ) -> None:
        if unit_id in self.ctx.bases:
            write_rounds_basis(self.ctx.folder, unit_id, self.ctx.bases[unit_id])
        record_round(self.ctx.folder, unit_id, round_number, report, ledger)
        mark_session_rounds(self.ctx.folder, unit_id, self.ctx.work_root is not None)
        if self.ctx.work_root is None:
            # this work is in the project: a parallel run's code is outdated
            clear_kept_code(self.ctx.folder, unit_id)
        clear_round_baseline(self.ctx.folder, unit_id)

    def _guarded_call(
        self,
        adapter: CodingAgentAdapter,
        unit: DialogueUnit,
        workdir: Path,
        prompt: str,
        round_number: int,
    ) -> tuple[AgentResult, list[str]]:
        """The implementer call, and which files of the harness it changed;
        those changes are undone (PBH-54), also when the call fails."""
        protected = Protected.take(workdir, unit.watch_dir)
        # a session's worktree is thrown away after a kill, the project is not
        record = None
        if workdir == self.ctx.folder.root:
            record = guard_dir(workdir) / f"call-{unit_slug(unit.unit_id)}.json"
            self.ctx.persist(protected, record)
        tampered: list[str] = []
        try:
            result = adapter.run(workdir, prompt, self.ctx.sandbox)
        finally:
            # copies are kept at the project: a session's worktree is removed later
            keep = self.ctx.folder.journal_dir / "reverted" / unit_slug(unit.unit_id)
            tampered.extend(protected.restore(keep / f"round-{round_number}"))
            if record is not None:
                record.unlink(missing_ok=True)
            # which session wrote there cannot be told, so no unit is blamed
            self.ctx.tell_of_project_changes()
        return result, tampered

    def _round_baseline(self, unit_id: str, watched: Path) -> dict[Path, tuple[int, int]]:
        """The snapshot to diff this round against: the one of the interrupted
        attempt of the same round, if there was one (PBH-42)."""
        stored = read_round_baseline(self.ctx.folder, unit_id)
        if stored is not None:
            return {watched / name: state for name, state in stored.items()}
        snapshot = snapshot_tree(watched)
        write_round_baseline(
            self.ctx.folder,
            unit_id,
            {path.relative_to(watched).as_posix(): state for path, state in snapshot.items()},
        )
        return snapshot
