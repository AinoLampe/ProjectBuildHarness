"""The bounded implementer <-> reviewer rounds of one unit."""

from pathlib import Path

from harness.adapters.coding import AgentResult, CodingAgentAdapter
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
    record_escalation,
    record_round,
    write_round_baseline,
)
from harness.protected import Protected, guard_dir
from harness.stages.context import StageContext
from harness.stages.escalations import Escalations
from harness.stages.review import (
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


class ReviewDialogue:
    """Runs the rounds of a unit until it passes or is escalated."""

    def __init__(self, ctx: StageContext) -> None:
        self.ctx = ctx
        self.escalations = Escalations(ctx)

    def run(self, adapter: CodingAgentAdapter, unit: DialogueUnit) -> DialogueOutcome:
        """Bounded implementer <-> reviewer rounds for one unit (concept
        §10.3-§10.4): fresh IA and RA processes every round, the round
        artifacts under `journal/` as the memory; crash-resumable."""
        escalation = latest_escalation_for(self.ctx.folder, unit.unit_id)
        if escalation is not None and escalation.resolution is None:
            # T-530: never silently re-attempt a unit with an unresolved escalation
            raise EscalationRequired(
                f"{unit.unit_id} has an open escalation from a previous run; resolve it with "
                f"`harness resolve --ticket {unit.unit_id} --answer ...` (or `--choose N`) "
                f"before running again: {escalation.context}"
            )
        escalation = self.escalations.decision_for(unit.unit_id, escalation)
        human_resolution = escalation.resolution if escalation is not None else None
        closed = {} if self.ctx.restore_failed else self.escalations.closed_findings(escalation)

        prior: ReviewFindings | None = unit.initial_ledger
        if prior is None and closed and escalation is not None:
            prior = ReviewFindings(
                round=0,
                verdict="changes_requested",
                findings=self.escalations.decided_ledger(escalation),
            )
        carried_note = ""
        if (
            unit.initial_ledger is None  # else a first check has judged them already
            and escalation is not None
            and escalation.carry_findings
            and self.escalations.still_holds(unit.unit_id, escalation)
        ):
            prior = ReviewFindings(
                round=0,
                verdict="changes_requested",
                findings=self.escalations.decided_ledger(escalation),
            )
            carried_note = "\n\n## Open findings of earlier review rounds\n" + render_ledger(
                prior.model_copy(update={"findings": prior.unresolved()})
            )
        previous_report: ResolutionReport | None = None
        round_number = 1
        done = read_rounds(self.ctx.folder, unit.unit_id)
        if done:
            last = latest_round(self.ctx.folder, unit.unit_id)
            assert last is not None
            prior, previous_report, round_number = last.findings, last.report, last.round + 1
            if last.findings.verdict == "pass":
                summary = last.report.summary if last.report else last.findings.summary
                return DialogueOutcome(last.report, summary, last.round)
        elif escalation is not None and self.escalations.settles(escalation):
            finished = self.escalations.finish_on_decision(unit, escalation)
            if finished is not None:
                return finished

        self.escalations.stop_for_unverifiable_findings(
            unit.unit_id, unit.escalation_kind, prior, escalation
        )
        agent_summary = ""
        while round_number <= self.ctx.max_review_rounds:
            if round_number == 1:
                prompt = unit.first_prompt + carried_note
            else:
                prompt = unit.round_prompt(
                    RoundContext(
                        round_number=round_number,
                        max_rounds=self.ctx.max_review_rounds,
                        ledger=render_ledger(
                            prior.model_copy(update={"findings": prior.unresolved()})
                            if prior
                            else None
                        ),
                        previous_report=previous_report.render() if previous_report else "(none)",
                        human_resolution=human_resolution,
                    )
                )
            workdir = self.ctx.work_root or self.ctx.folder.root
            if self.ctx.work_root is not None:
                # the prompt names project paths (frozen spec, epic file);
                # point them at this session's checkout of the same files
                prompt = prompt.replace(str(self.ctx.folder.root), str(self.ctx.work_root))
            watched = unit.watch_dir or workdir
            before = self._round_baseline(unit.unit_id, watched)
            agent_result, tampered = self._guarded_call(
                adapter, unit, workdir, prompt, round_number
            )
            if not agent_result.success:
                # PBH-42: a failed call is not a piece of work to review
                raise AgentCallFailed(
                    f"{unit.unit_id}: the implementer call failed: {agent_result.summary}"
                )
            changed = diff_changed_paths(before, snapshot_tree(watched))
            agent_summary = agent_result.summary

            report: ResolutionReport | None
            try:
                report = parse_structured(agent_result.summary, ResolutionReport).model_copy(
                    update={"round": round_number}
                )
                report = report.validate_against(prior)
            except StageError:
                report = None  # no re-ask process for agent output (000-overview §6)
            if report is not None:
                for decision in report.decisions:
                    record_decision(
                        self.ctx.folder,
                        DecisionRecord(
                            timestamp=self.ctx.clock.now(),
                            ticket=unit.unit_id,
                            conflict=decision.conflict,
                            resolution=decision.resolution,
                            reasoning=decision.reasoning,
                        ),
                    )
                if report.open_questions:
                    self.escalations.ambiguity(unit, report.open_questions, prior, escalation)

            for_review = _without_objective(prior)
            rpt_findings: list[Finding] = []
            if report is None:
                rpt_findings = [
                    report_finding(
                        round_number,
                        "the implementer produced no valid ResolutionReport this round",
                    )
                ]
                for_review = (
                    for_review
                    or ReviewFindings(round=round_number - 1, verdict="changes_requested")
                ).model_copy(
                    update={
                        "findings": [*(for_review.findings if for_review else []), *rpt_findings]
                    }
                )
            gate = unit.review(
                round_number,
                for_review,
                report.render() if report else "(no report)",
                changed,
                human_resolution,
            )
            ledger = gate.findings or ReviewFindings(
                round=round_number, verdict="pass" if gate.passed else "changes_requested"
            )
            if gate.llm_verdict is None and prior is not None and not gate.passed:
                # objective red, no reviewer turn: keep the prior findings and
                # attach the fresh synthetic F-OBJ blockers
                kept = _without_objective(for_review)
                ledger = ledger.model_copy(
                    update={"findings": [*(kept.findings if kept else []), *ledger.findings]}
                )
            elif rpt_findings and not any(f.id == rpt_findings[0].id for f in ledger.findings):
                ledger = ledger.model_copy(update={"findings": [*ledger.findings, *rpt_findings]})
            ledger, passed = self.escalations.apply_closed(
                ledger.model_copy(update={"round": round_number}), gate, closed
            )
            if not self.ctx.require_llm_review and prior is not None:
                # no reviewer says anything about them: open ones that do not
                # block stay in the ledger (PBH-74)
                listed = {f.id for f in ledger.findings}
                left = [f for f in prior.unresolved() if f.id not in listed and not f.from_harness]
                ledger = ledger.model_copy(update={"findings": [*left, *ledger.findings]})
            ledger = ledger.validate_verdict(self.ctx.blocking_severities)
            if tampered:
                passed = False
                ledger = ledger.model_copy(
                    update={
                        "verdict": "changes_requested",
                        "findings": [*ledger.findings, _tamper_finding(tampered)],
                    }
                )
            if unit.unit_id in self.ctx.bases:
                write_rounds_basis(self.ctx.folder, unit.unit_id, self.ctx.bases[unit.unit_id])
            record_round(self.ctx.folder, unit.unit_id, round_number, report, ledger)
            mark_session_rounds(self.ctx.folder, unit.unit_id, self.ctx.work_root is not None)
            if self.ctx.work_root is None:
                # this work is in the project: a parallel run's code is outdated
                clear_kept_code(self.ctx.folder, unit.unit_id)
            clear_round_baseline(self.ctx.folder, unit.unit_id)

            if passed and ledger.verdict == "pass":
                summary = (report.summary if report else "") or agent_summary
                return DialogueOutcome(report, summary, round_number)
            prior, previous_report = ledger, report
            round_number += 1

        assert prior is not None
        proposals = self.escalations.proposals(
            unit, prior, previous_report.render() if previous_report else ""
        )
        # before the record: a kill in between must not leave a new question
        # with the replaced code behind it
        self.escalations.forget_replaced_code(unit.unit_id)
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
