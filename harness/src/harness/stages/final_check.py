"""The final acceptance pass against the original requirements."""

from harness.build_plan import (
    EpicSpec,
)
from harness.core.errors import StageError
from harness.drift import (
    DRIFT,
    decision_section,
    drift_proposals,
    without_accepted,
)
from harness.freeze import FrozenSpecContent
from harness.journal import (
    FINAL_ACCEPTANCE_MARKER,
    EscalationRecord,
    ProgressEntry,
    read_progress,
    record_escalation,
    record_progress,
)
from harness.phases import DeferredTicket, final_check_note
from harness.prompts import render_prompt
from harness.stages.context import StageContext
from harness.stages.requirements import parse_requirement_lines
from harness.stages.review import (
    run_objective_checks,
)


class FinalCheck:
    """The last check of the assembled implementation."""

    def __init__(self, ctx: StageContext) -> None:
        self.ctx = ctx

    @staticmethod
    def drift_question(context: str) -> str:
        return (
            f"{context}. Answer with `harness resolve --choose 1` (additional tickets), "
            "`--choose 2` (accept) or `--answer`."
        )

    def drift_unsettled(self, drift: EscalationRecord | None) -> bool:
        """Older journals recorded the final check as done even when it found
        differences; such a record (no round) does not count then."""
        entries = [e for e in read_progress(self.ctx.folder) if e.ticket == FINAL_ACCEPTANCE_MARKER]
        return drift is not None and bool(entries) and entries[-1].rounds == 0

    def _render_final_acceptance(
        self,
        requirements_text: str,
        frozen_concept: str,
        epics: list[EpicSpec],
        checklist: str = "",
    ) -> str:
        epics_text = (
            "\n".join(f"- {e.id}: {e.goal} ({len(e.scenarios)} scenario(s))" for e in epics)
            or "(none)"
        )
        return render_prompt(
            "final_acceptance",
            self.ctx.prompt_version,
            {
                "requirements": requirements_text,
                "requirement_checklist": checklist or "(no normalised requirements)",
                "frozen_concept": frozen_concept,
                "epics": epics_text,
            },
            template_dir=self.ctx.template_dir,
        )

    def run(
        self,
        requirements_text: str,
        frozen: FrozenSpecContent,
        epics: list[EpicSpec],
        drift: EscalationRecord | None,
        deferred: list[DeferredTicket],
        later_requirements: set[str],
    ) -> list[str]:
        """The final check; returns the open question it raises, if any. It
        counts as done only when it passes."""
        folder = self.ctx.folder
        if self.ctx.require_tests_green:
            # T-520/T-670: the increment's regression net, run once —
            # the activated epic tests are part of the full suite.
            full_suite = run_objective_checks(self.ctx.sandbox, [], self.ctx.checks)
            if not full_suite.all_passed:
                raise StageError(
                    "final full-suite regression check failed after all epics closed:\n"
                    f"{full_suite.output}"
                )
        checklist = "\n".join(
            f"- {line.id} ({line.priority}): {line.text}"
            for line in parse_requirement_lines(frozen.requirements_text)
            if line.id not in later_requirements
        )
        prompt = (
            self._render_final_acceptance(requirements_text, frozen.concept_text, epics, checklist)
            + final_check_note(deferred)
            + decision_section(drift)
        )
        # read-only: validating the assembled implementation is a judgment
        # call, not an edit — uses the reviewer path (T-410), never the
        # write-capable implementer.
        verdict = self.ctx.reviewer.review(
            FINAL_ACCEPTANCE_MARKER, [folder.src_dir], frozen.concept_text, "", prompt
        )
        ledger = verdict.findings
        if later_requirements:
            now = [f for f in ledger.findings if f.location not in later_requirements]
            if now != ledger.findings:
                ledger = ledger.model_copy(update={"findings": now})
                if not self.ctx.blocking(now):
                    ledger = ledger.model_copy(update={"verdict": "pass"})
        if drift is not None and drift.closed:
            findings = without_accepted(ledger.findings, drift.closed)
            if findings != ledger.findings:
                ledger = ledger.model_copy(update={"findings": findings})
                if not self.ctx.blocking(findings):
                    ledger = ledger.model_copy(update={"verdict": "pass"})
        ledger = ledger.validate_verdict(self.ctx.blocking_severities)
        summary = "; ".join(f.render() for f in ledger.unresolved()) or "no drift found"
        if ledger.verdict == "pass":
            record_progress(
                folder,
                ProgressEntry(
                    timestamp=self.ctx.clock.now(),
                    ticket=FINAL_ACCEPTANCE_MARKER,
                    summary=summary,
                    frozen_version=self.ctx.frozen_version,
                    basis=self.ctx.bases[FINAL_ACCEPTANCE_MARKER],
                    rounds=1,
                ),
            )
            return []
        context = f"final acceptance pass found drift: {summary}"
        record_escalation(
            folder,
            EscalationRecord(
                timestamp=self.ctx.clock.now(),
                kind=DRIFT,
                ticket=None,
                context=context,
                ledger=ledger.unresolved(),
                proposals=drift_proposals(ledger.unresolved()),
            ),
        )
        return [self.drift_question(context)]
