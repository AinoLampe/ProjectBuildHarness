"""Stage 3 — implementation driver (concept §10): drive the coding agent
through the tickets in dependency order, gate each with the review gate
(T-200), retry-then-escalate on failure, journal everything, and close the
loop with a final acceptance pass against the original requirements.
"""

import os
from dataclasses import dataclass, replace
from pathlib import Path

from harness.adapters.coding import CodingAgentAdapter
from harness.build_plan import (
    TicketSpec,
    acceptance_unit_id,
    close_unit_id,
    expand_units,
    load_tickets_and_epics,
    plan_build_order,
    unit_bases,
)
from harness.completion import (
    built_units,
    outdated_units,
    set_aside_tests,
)
from harness.core.clock import archive_stamp
from harness.core.errors import StageError
from harness.drift import (
    is_open,
    latest_drift,
)
from harness.folder import ProjectFolder
from harness.freeze import is_stale, read_frozen
from harness.journal import (
    FINAL_ACCEPTANCE_MARKER,
    DecisionRecord,
    ask_old_answers_again,
    latest_escalation_for,
    record_decision,
    resume_state,
)
from harness.phases import deferred_tickets, epic_note
from harness.stages.base import StageResult, declared_io_for
from harness.stages.context import StageContext
from harness.stages.dialogue import ReviewDialogue
from harness.stages.epics import EpicUnits
from harness.stages.escalations import Escalations
from harness.stages.final_check import FinalCheck
from harness.stages.takeover import Takeover
from harness.stages.units import DialogueOutcome


@dataclass
class ImplementStage(StageContext):
    @property
    def escalations(self) -> Escalations:
        return Escalations(self)

    @property
    def dialogue(self) -> ReviewDialogue:
        return ReviewDialogue(self)

    @property
    def epics(self) -> EpicUnits:
        return EpicUnits(self)

    @property
    def takeover(self) -> Takeover:
        return Takeover(self)

    @property
    def final_check(self) -> FinalCheck:
        return FinalCheck(self)

    def session_view(self, root: Path) -> "ImplementStage":
        """This stage working inside `root` — a parallel session's worktree
        (PBH-6): the sandbox, the agent's working directory and the reviewer
        are rooted there, while journal and spec writes still go to the
        project folder. Nothing is shared with the sequential path."""
        rooted = getattr(self.reviewer, "with_root", None)
        linked = self._linked_into(root)
        # an in-container reviewer needs the same mounts
        shared = {"read_only": linked} if linked else {}
        view = replace(
            self,
            sandbox=self.sandbox.for_root(root, read_only=linked),
            reviewer=rooted(root, **shared) if callable(rooted) else self.reviewer,
            work_root=root,
            parallel_implementation_enabled=False,
        )
        view.checks = self.checks
        view.rebuilt = self.rebuilt
        view.bases = self.bases
        view.project_guard = self.project_guard
        return view

    def _linked_into(self, worktree: Path) -> list[Path]:
        """The project's dependency directories that `worktree` links to. A
        container only sees them if they are mounted where the link points
        (PBH-58); Windows paths cannot be mounted that way."""
        project = self.folder.root.resolve()
        linked: list[Path] = []
        for entry in self.parallel_link_paths:
            source, link = project / entry, worktree / entry
            # only the link the harness made: an agent must not choose a mount
            if os.name != "nt" and link.is_symlink() and Path(os.readlink(link)) == source:
                linked.append(source)
        return linked

    @property
    def inputs(self) -> list[Path]:
        version_dir = self.folder.spec_lock_dir / self.frozen_version
        ticket_paths = self.folder.ticket_files()
        return [
            version_dir / "concept.md",
            version_dir / "guidelines.md",
            version_dir / "requirements-normalised.md",
            self.folder.requirements_md,
            *ticket_paths,
            *self.folder.epic_files(),
        ]

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
            self.folder.journal_progress_md,
            self.folder.journal_progress_json,
        ]

    def implement_one_ticket(
        self, adapter: CodingAgentAdapter, spec: TicketSpec
    ) -> DialogueOutcome:
        escalation = latest_escalation_for(self.folder, spec.id)
        resolution = escalation.resolution if escalation is not None else None
        return self.dialogue.run(adapter, self.ticket_unit(spec, resolution))

    def run(self, folder: ProjectFolder, adapter: CodingAgentAdapter) -> StageResult:
        guard = declared_io_for(self, folder)
        if is_stale(folder, self.frozen_version):
            raise StageError(
                f"frozen spec version {self.frozen_version} has been superseded by a later "
                "freeze; re-run against the current frozen version (T-330)"
            )
        if not self.require_tests_green and not self.require_llm_review:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict=(
                        "implementation.review.require_tests_green and require_llm_review "
                        "are both false"
                    ),
                    resolution=(
                        "every ticket's review gate in this run passes trivially, with no "
                        "automated checks and no LLM review"
                    ),
                    reasoning=(
                        "explicit project configuration (T-400) — recorded here so the gap "
                        "is visible in the audit trail rather than silent"
                    ),
                ),
            )
        if self.parallel_active:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict="implementation.parallel_implementation_enabled is true",
                    resolution=(
                        f"independent tickets are implemented concurrently, up to "
                        f"{self.max_parallel_sessions} sessions, each in its own git worktree; "
                        "finished units are merged into an integration branch one at a time"
                    ),
                    reasoning=(
                        "explicit project configuration (PBH-4) — recorded because parallel "
                        "sessions spend budget faster and can cause merge conflicts"
                    ),
                ),
            )
        frozen = read_frozen(folder, self.frozen_version)
        self.checks = frozen.checks
        requirements_text = guard.read_text(folder.requirements_md) or ""

        tickets, epic_specs = load_tickets_and_epics(folder, guard.read_text)
        specs = {spec.id: spec for spec in tickets}
        # PBH-60: an epic whose tickets all belong to later phases is not
        # started, and a split one says which part is still to come
        deferred = deferred_tickets(folder)
        grouped_order = [
            group for group in plan_build_order(list(specs.values()), epic_specs) if group[1]
        ]
        active = {epic_id for epic_id, _ticket_ids in grouped_order}
        waiting = {r for e in epic_specs if e.id not in active for r in e.requirement_ids}
        waiting -= {r for e in epic_specs if e.id in active for r in e.requirement_ids}
        later_requirements = waiting if deferred else set[str]()
        unmarked = {epic.id: epic.text for epic in epic_specs}
        epic_specs = [
            replace(epic, text=epic.text + epic_note(deferred, epic.id))
            for epic in epic_specs
            if epic.id in active
        ]
        units = expand_units(grouped_order, acceptance_tests=self.epics_acceptance_tests)
        if not self.epics_acceptance_tests:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict="implementation.epics.acceptance_tests is false",
                    resolution=(
                        "no epic acceptance-test units are run; each epic gate runs the full "
                        "suite and the epic close review only"
                    ),
                    reasoning=(
                        "explicit project configuration (T-670) — recorded so the missing "
                        "end-to-end verification is visible in the audit trail"
                    ),
                ),
            )

        state = resume_state(
            folder, all_units=[*units, FINAL_ACCEPTANCE_MARKER], frozen_version=self.frozen_version
        )
        epics_by_id = {epic.id: epic for epic in epic_specs}
        self.bases, plain = unit_bases(specs, epic_specs, unmarked)
        outdated = outdated_units(folder, self.bases, plain)
        self.rebuilt = built_units(folder) | outdated
        for epic in epic_specs:
            if acceptance_unit_id(epic.id) in outdated:
                stamp = archive_stamp(self.clock.now())
                set_aside_tests(folder, epic.id, folder.spec_invalidated_dir / f"edited-{stamp}")
        completed = set(state.completed) - outdated
        ask_old_answers_again(folder, self.clock.now(), done=completed, basis=self.decision_key)

        blocking_questions: list[str] = []
        if self.parallel_active:
            from harness.stages.parallel import run_epics_parallel

            blocking_questions = run_epics_parallel(
                self, adapter, specs, epics_by_id, grouped_order, completed
            )
        else:
            open_tickets = [
                t for _epic, tickets in grouped_order for t in tickets if t not in completed
            ]
            self.takeover.stop_for_held_back_work(open_tickets)
            self.takeover.take_over_from_parallel_run(open_tickets)
            for epic_id, ticket_ids in grouped_order:
                epic = epics_by_id[epic_id]
                if self.epics_acceptance_tests and acceptance_unit_id(epic_id) not in completed:
                    self.record_unit(
                        acceptance_unit_id(epic_id), self.epics.run_acceptance(adapter, epic)
                    )
                for ticket_id in ticket_ids:
                    if ticket_id in completed:
                        continue
                    self.record_unit(
                        ticket_id, self.implement_one_ticket(adapter, specs[ticket_id])
                    )
                if close_unit_id(epic_id) not in completed:
                    self.record_unit(close_unit_id(epic_id), self.epics.run_gate(adapter, epic))
        if blocking_questions:
            # parallel mode: independent work finished, but escalated units
            # block their dependents — no final pass over an incomplete tree
            return StageResult(
                outputs_written=[folder.journal_progress_md, folder.journal_progress_json],
                blocking_questions=blocking_questions,
            )
        drift = latest_drift(folder)
        if is_open(drift) and drift is not None and drift.proposals:
            # PBH-44: shown on every run until the user has answered
            blocking_questions = [self.final_check.drift_question(drift.context)]
        elif FINAL_ACCEPTANCE_MARKER not in completed or self.final_check.drift_unsettled(drift):
            blocking_questions = self.final_check.run(
                requirements_text, frozen, epic_specs, drift, deferred, later_requirements
            )

        return StageResult(
            outputs_written=[
                folder.journal_progress_md,
                folder.journal_progress_json,
            ],
            blocking_questions=blocking_questions,
        )
