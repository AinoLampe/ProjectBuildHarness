"""The units of an epic (T-670): its acceptance tests, written first, and the
gate that closes it."""

import os
from dataclasses import replace
from pathlib import Path

from harness.adapters.coding import CodingAgentAdapter
from harness.build_plan import (
    EpicSpec,
    acceptance_unit_id,
    close_unit_id,
)
from harness.completion import (
    record_activated_tests,
)
from harness.contracts import (
    Finding,
    ReviewFindings,
)
from harness.journal import (
    AcceptanceBaseline,
    latest_escalation_for,
    read_progress,
    read_rounds,
    write_acceptance_baseline,
)
from harness.prompts import render_prompt
from harness.protected import is_link, real_files
from harness.sandbox import TIMEOUT_EXIT_CODE
from harness.stages.context import StageContext
from harness.stages.dialogue import ReviewDialogue
from harness.stages.escalations import Escalations
from harness.stages.review import (
    SKIPPED_OBJECTIVE,
    GateResult,
    ObjectiveResult,
    clip_output,
    render_ledger,
    run_epic_gate_checks,
    run_epic_review,
)
from harness.stages.units import DialogueOutcome, DialogueUnit

_REBUILD_BASELINE_NOTE = (
    "This epic is being rebuilt and code from the earlier build may still be there, so "
    "tests of unchanged behaviour may pass already; that is not a finding.\n"
)


class EpicUnits:
    """Builds and runs the acceptance-test and close units of epics."""

    def __init__(self, ctx: StageContext) -> None:
        self.ctx = ctx
        self.escalations = Escalations(ctx)
        self.dialogue = ReviewDialogue(ctx)

    def _review_epic(
        self,
        *,
        mode: str,
        unit_id: str,
        epic: EpicSpec,
        unit_context: str,
        changed_paths: list[Path],
        objective: ObjectiveResult,
        round_number: int,
        prior: ReviewFindings | None,
        report_md: str,
        extra_findings: list[Finding] | None = None,
        decision: str | None = None,
    ) -> GateResult:
        request = self.ctx.review_request(
            unit_id, epic.text, changed_paths, round_number, prior, report_md, decision
        )
        return run_epic_review(
            request,
            objective,
            mode=mode,
            unit_context=unit_context,
            extra_findings=extra_findings or [],
        )

    def acceptance_objective(self, epic: EpicSpec) -> tuple[ObjectiveResult, list[Finding]]:
        """`ruff check` on the pending tests (syntax/style only — never
        pyright, never a green run) plus the one baseline run, recorded in
        the journal. A green baseline is a `major` finding."""
        pending = self.ctx.folder.spec_epic_acceptance_dir(epic.id)
        files = [p for p in real_files(pending) if p.suffix == ".py"]
        if not files:
            missing = f"no acceptance test files were found under {self.ctx.rel(pending)}"
            return (
                ObjectiveResult(
                    tests_passed=False,
                    lint_passed=True,
                    format_passed=True,
                    types_passed=True,
                    output=missing,
                    details={"tests": missing},
                ),
                [],
            )
        rel = self.ctx.rel(pending)
        checks = self.ctx.checks
        if checks is None:
            lint = self.ctx.sandbox.run(["ruff", "check", rel])
            lint_output = f"$ ruff check {rel}\n{clip_output(lint.stdout, lint.stderr)}"
            lint_exit = lint.exit_code
            lint_details = clip_output(lint.stdout, lint.stderr)
            baseline_command = ["pytest", rel]
        else:
            # a declared toolchain has no path-scoped lint command to run
            lint_output = "(lint of the pending tests: not declared)"
            lint_exit = 0
            lint_details = ""
            baseline_command = [*(checks.e2e_test or checks.test)]
            if not checks.e2e_test and checks.test_scope_style == "append_paths":
                baseline_command.append(rel)
        baseline = self.ctx.sandbox.run(baseline_command)
        # PBH-40: red means that tests ran and failed. pytest says so with exit
        # code 1; other tools only give zero / non-zero.
        is_pytest = any(Path(part).name in ("pytest", "py.test") for part in baseline_command)
        timed_out = baseline.exit_code == TIMEOUT_EXIT_CODE
        expected_red = (
            baseline.exit_code == 1 if is_pytest else baseline.exit_code != 0 and not timed_out
        )
        if expected_red:
            baseline_state = "red, as expected"
        elif baseline.exit_code == 0:
            baseline_state = "GREEN"
        else:
            baseline_state = f"tests did not run, exit code {baseline.exit_code}"
        tail = (baseline.stdout + baseline.stderr)[-1500:]
        write_acceptance_baseline(
            self.ctx.folder,
            AcceptanceBaseline(epic=epic.id, expected_red=expected_red, output_tail=tail),
        )
        objective = ObjectiveResult(
            tests_passed=True,
            lint_passed=lint_exit == 0,
            format_passed=True,
            types_passed=True,
            output=(
                f"{lint_output}\n$ {' '.join(baseline_command)}  "
                f"(baseline: {baseline_state})\n{tail}"
            ),
            details={"lint": lint_details},
        )
        extra: list[Finding] = []
        if not expected_red and baseline.exit_code != 0:
            extra.append(
                Finding(
                    id="F-OBJ-B1",
                    severity="major",
                    category="tests",
                    location=rel,
                    description=(
                        f"the acceptance tests did not run (exit code {baseline.exit_code}: "
                        f"{'time limit' if timed_out else 'collection error or no tests'}), "
                        "so they are not a red baseline:\n"
                        f"{tail}"
                    ),
                    required_action=(
                        "make every test run and fail; import the code under test inside "
                        "the test functions"
                    ),
                )
            )
        elif not expected_red and acceptance_unit_id(epic.id) not in self.ctx.rebuilt:
            extra.append(
                Finding(
                    id="F-OBJ-B1",
                    severity="major",
                    category="tests",
                    location=rel,
                    description=(
                        "the acceptance test does not test the epic: it passes before any of "
                        "the epic's code exists"
                    ),
                    required_action="make the tests fail until the epic's capability is built",
                )
            )
        return objective, extra

    def _acceptance_unit(self, epic: EpicSpec, human_resolution: str | None) -> DialogueUnit:
        pending = self.ctx.folder.spec_epic_acceptance_dir(epic.id)
        unit_id = acceptance_unit_id(epic.id)

        def review(
            round_number: int,
            prior: ReviewFindings | None,
            report_md: str,
            changed: list[Path],
            decision: str | None,
        ) -> GateResult:
            objective, extra = self.acceptance_objective(epic)
            context = (
                f"Pending acceptance tests directory: {self.ctx.rel(pending)}\n"
                f"Scenarios to cover: {len(epic.scenarios)}\n"
                f"{_REBUILD_BASELINE_NOTE if unit_id in self.ctx.rebuilt else ''}"
                "Baseline run (the tests must fail before the epic's code exists):\n"
                f"{objective.output}"
            )
            return self._review_epic(
                mode="acceptance-test",
                unit_id=unit_id,
                epic=epic,
                unit_context=context,
                changed_paths=changed or [p for p in real_files(pending) if p.suffix == ".py"],
                objective=objective,
                round_number=round_number,
                prior=prior,
                report_md=report_md,
                extra_findings=extra,
                decision=decision,
            )

        def checks_pass() -> bool:
            objective, extra = self.acceptance_objective(epic)
            return objective.all_passed and not extra

        first_prompt = render_prompt(
            "epic_acceptance_test_write",
            self.ctx.prompt_version,
            {
                "epic_id": epic.id,
                "epic_text": epic.text,
                "pending_dir": str(pending),
                "project_state_path": str(self.ctx.frozen_version_dir / "project-state.md"),
                "overview_path": str(self.ctx.folder.spec_tickets_overview_md),
                "frozen_concept_path": str(self.ctx.frozen_version_dir / "concept.md"),
                "frozen_guidelines_path": str(self.ctx.frozen_version_dir / "guidelines.md"),
            },
            template_dir=self.ctx.template_dir,
        )
        if unit_id in self.ctx.rebuilt:
            first_prompt += f"\n\n## Rebuild\n{_REBUILD_BASELINE_NOTE}"
        return DialogueUnit(
            unit_id=unit_id,
            ticket_text=epic.text,
            first_prompt=self.ctx.with_human_resolution(first_prompt, human_resolution),
            round_prompt=lambda ctx: self.ctx.render_round(unit_id, epic.text, ctx, epic.id),
            review=review,
            checks_pass=checks_pass,
            watch_dir=pending,
        )

    def activate_acceptance_tests(self, epic: EpicSpec) -> None:
        """Move the pending tests into `tests/e2e/<epic>/` (idempotent: a
        no-op once moved or when the epic has none)."""
        pending = self.ctx.folder.spec_epic_acceptance_dir(epic.id)
        if not self.ctx.epics_acceptance_tests or not pending.is_dir() or is_link(pending):
            return
        target_root = self.ctx.folder.tests_e2e_dir(epic.id)
        sources = real_files(pending)
        record_activated_tests(
            self.ctx.folder, epic.id, [target_root / p.relative_to(pending) for p in sources]
        )
        for source in sources:
            target = target_root / source.relative_to(pending)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
        directories = [Path(current) for current, _, _ in os.walk(pending)]
        for directory in sorted(directories[1:], reverse=True):
            if not is_link(directory) and not any(directory.iterdir()):
                directory.rmdir()
        if not any(pending.iterdir()):
            pending.rmdir()

    def _epic_ticket_digest(self, epic: EpicSpec) -> tuple[str, list[Path]]:
        """Tickets with their final resolution summaries, and the union of
        changed files across the epic's round reports."""
        summaries = {e.ticket: e.summary for e in read_progress(self.ctx.folder)}
        lines: list[str] = []
        changed: dict[str, None] = {}
        for ticket_id in epic.ticket_ids:
            lines.append(f"- {ticket_id}: {summaries.get(ticket_id, '(no summary recorded)')}")
            for record in read_rounds(self.ctx.folder, ticket_id):
                for path in record.report.changed_files if record.report else []:
                    changed[path] = None
        return "\n".join(lines) or "(no tickets)", [Path(p) for p in changed]

    def _close_objective(self, epic: EpicSpec) -> ObjectiveResult:
        e2e = self.ctx.folder.tests_e2e_dir(epic.id)
        if not self.ctx.require_tests_green:
            return SKIPPED_OBJECTIVE
        return run_epic_gate_checks(
            self.ctx.sandbox,
            self.ctx.rel(e2e) if self.ctx.epics_acceptance_tests and e2e.is_dir() else None,
            self.ctx.checks,
        )

    def _close_check(
        self,
        epic: EpicSpec,
        round_number: int,
        prior: ReviewFindings | None,
        report_md: str,
        decision: str | None = None,
    ) -> GateResult:
        objective = self._close_objective(epic)
        digest, changed = self._epic_ticket_digest(epic)
        return self._review_epic(
            mode="close",
            unit_id=close_unit_id(epic.id),
            epic=epic,
            unit_context=f"Tickets of this epic and their final summaries:\n{digest}",
            changed_paths=changed,
            objective=objective,
            round_number=round_number,
            prior=prior,
            report_md=report_md,
            decision=decision,
        )

    def _close_unit(
        self, epic: EpicSpec, human_resolution: str | None, initial: GateResult | None
    ) -> DialogueUnit:
        unit_id = close_unit_id(epic.id)
        initial_ledger = initial.findings if initial is not None else None
        first_prompt = render_prompt(
            "epic_close",
            self.ctx.prompt_version,
            {
                "epic_id": epic.id,
                "epic_text": epic.text,
                "e2e_dir": self.ctx.rel(self.ctx.folder.tests_e2e_dir(epic.id)),
                "failing_output": (
                    initial.objective.output if initial is not None else "(see the ledger)"
                ),
                "ledger": render_ledger(initial_ledger),
                "frozen_concept_path": str(self.ctx.frozen_version_dir / "concept.md"),
                "frozen_guidelines_path": str(self.ctx.frozen_version_dir / "guidelines.md"),
            },
            template_dir=self.ctx.template_dir,
        )
        return DialogueUnit(
            unit_id=unit_id,
            ticket_text=epic.text,
            first_prompt=self.ctx.with_human_resolution(first_prompt, human_resolution),
            round_prompt=lambda ctx: self.ctx.render_round(unit_id, epic.text, ctx, epic.id),
            review=lambda n, prior, report_md, _changed, decision: self._close_check(
                epic, n, prior, report_md, decision
            ),
            checks_pass=lambda: self._close_objective(epic).all_passed,
            escalation_kind="epic_gate",
            initial_ledger=initial_ledger,
        )

    def run_gate(self, adapter: CodingAgentAdapter, epic: EpicSpec) -> DialogueOutcome:
        """The epic gate (concept section 10.7): activate the pending tests,
        run e2e + full suite + linters, have the RA review the epic as a
        whole; on failure run the review dialogue on `E0N::close`."""
        self.activate_acceptance_tests(epic)
        unit_id = close_unit_id(epic.id)
        escalation = latest_escalation_for(self.ctx.folder, unit_id)
        resolution = escalation.resolution if escalation is not None else None
        initial: GateResult | None = None
        open_ = escalation is not None and escalation.resolution is None
        finishes = (
            escalation is not None
            and not open_
            and self.escalations.settles(escalation)
            and self._close_objective(epic).all_passed
        )
        if not read_rounds(self.ctx.folder, unit_id) and not open_ and not finishes:
            # the first check below passes a unit without a review round
            self.escalations.stop_for_unverifiable_findings(unit_id, "epic_gate", None, escalation)
            closed = self.escalations.closed_findings(escalation)
            carried = (
                escalation is not None
                and escalation.carry_findings
                and self.escalations.still_holds(unit_id, escalation)
            )
            prior = (
                ReviewFindings(
                    round=0,
                    verdict="changes_requested",
                    findings=self.escalations.decided_ledger(escalation),
                )
                if escalation is not None and (closed or carried)
                else None
            )
            initial = self._close_check(epic, 1, prior, "", resolution)
            passed = initial.passed
            if initial.findings is not None:
                ledger, passed = self.escalations.apply_closed(initial.findings, initial, closed)
                initial = replace(initial, findings=ledger, passed=passed)
            if passed:
                return DialogueOutcome(
                    None, "epic gate passed: end-to-end tests, full suite and review green", 0
                )
        return self.dialogue.run(adapter, self._close_unit(epic, resolution, initial))

    def run_acceptance(self, adapter: CodingAgentAdapter, epic: EpicSpec) -> DialogueOutcome:
        escalation = latest_escalation_for(self.ctx.folder, acceptance_unit_id(epic.id))
        resolution = escalation.resolution if escalation is not None else None
        return self.dialogue.run(adapter, self._acceptance_unit(epic, resolution))
