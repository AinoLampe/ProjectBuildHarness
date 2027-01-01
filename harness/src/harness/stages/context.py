"""What the parts of the implementation stage share: its settings, what `run()`
learns about the project, the prompts of a ticket and the guard of the project's files."""

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Self

from harness.adapters.coding import InspectorAdapter
from harness.budget import BudgetGuard
from harness.build_plan import (
    TicketSpec,
)
from harness.contracts import (
    DEFAULT_BLOCKING_SEVERITIES,
    CheckCommands,
    Finding,
    ReviewFindings,
    Severity,
)
from harness.core.callbacks import ignore
from harness.core.clock import Clock
from harness.core.names import ticket_of_unit
from harness.folder import ProjectFolder
from harness.journal import (
    ProgressEntry,
    clear_kept_code,
    record_progress,
    set_aside_count,
)
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.protected import Protected, guard_dir
from harness.sandbox import Sandbox
from harness.stages.review import (
    GateResult,
    ReviewerAdapter,
    ReviewRequest,
    run_objective_checks,
    run_review_gate,
)
from harness.stages.units import DialogueOutcome, DialogueUnit, ReviewCallable, RoundContext

_REBUILD_NOTE = (
    "\n\n## Rebuild\nAn earlier build of this work may already be in the project. The "
    "text above is what counts now: keep what already satisfies it and change the rest. "
    "Code that already satisfies it needs no change."
)
# parallel sessions restore the same project files
_PROJECT_LOCK = threading.Lock()


@dataclass
class StageContext:
    folder: ProjectFolder
    frozen_version: str
    clock: Clock
    sandbox: Sandbox
    reviewer: ReviewerAdapter
    max_review_rounds: int = 3
    blocking_severities: tuple[Severity, ...] = DEFAULT_BLOCKING_SEVERITIES
    # read-only agent used to write escalation proposals (T-660); `None` or
    # a failing/unparseable call falls back to the fixed proposal list
    proposals_inspector: InspectorAdapter | None = None
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    require_tests_green: bool = True
    require_llm_review: bool = True
    # write each epic's e2e acceptance tests first (T-670)
    epics_acceptance_tests: bool = True
    # concurrent implementation in git worktrees (PBH-2); off or 1 = sequential
    parallel_implementation_enabled: bool = False
    max_parallel_sessions: int = 1
    parallel_link_paths: tuple[str, ...] = ()
    # parallel mode: the run's budget guard (sessions reserve headroom before
    # they start) and the worst-case cost reserved per session (PBH-7)
    budget: BudgetGuard | None = None
    session_reserve_usd: float = 0.0
    # tells the user something while the stage runs
    notify: Callable[[str], None] = field(default=ignore)
    # files of the user's that may be uncommitted when parallel mode starts
    input_files: tuple[Path, ...] = ()
    # directory the agent works in when it is not the project root: one git
    # worktree per parallel session (PBH-6); journal/spec stay at the root
    work_root: Path | None = None
    # parallel mode: the worktree holds the escalated unit's code again (PBH-45)
    code_restored: bool = False
    # the accepted code no longer merges: the decision closes nothing
    restore_failed: bool = False
    # the guidelines' declared check commands, read from the frozen spec in
    # `run()` (T-700); `None` keeps the Python defaults
    checks: CheckCommands | None = field(default=None, repr=False)
    # set in `run()` (PBH-38): units finished before, whose code may exist, and
    # the hash of the text each unit is made from
    rebuilt: set[str] = field(default_factory=set[str], repr=False)
    # units whose escalated code is not in the project and is not coming back
    code_elsewhere: set[str] = field(default_factory=set[str], repr=False)
    bases: dict[str, str] = field(default_factory=dict[str, str], repr=False)
    project_guard: Protected | None = field(default=None, repr=False)

    @property
    def parallel_active(self) -> bool:
        return self.parallel_implementation_enabled and self.max_parallel_sessions > 1

    @property
    def frozen_version_dir(self) -> Path:
        return self.folder.spec_lock_dir / self.frozen_version

    @property
    def concept_path(self) -> str:
        return str(self.frozen_version_dir / "concept.md")

    @property
    def guidelines_path(self) -> str:
        return str(self.frozen_version_dir / "guidelines.md")

    def _epic_file_path(self, epic_id: str) -> str:
        matches = sorted(self.folder.spec_tickets_epics_dir.glob(f"{epic_id}-*.md"))
        return str(matches[0]) if matches else f"(no epic file found for {epic_id})"

    def _pending_dir_text(self, epic_id: str) -> str:
        if not self.epics_acceptance_tests:
            return "(none — epic acceptance tests are disabled for this project)"
        return str(self.folder.spec_epic_acceptance_dir(epic_id))

    def _render_bootstrap(self, ticket_id: str, ticket_text: str, epic_id: str) -> str:
        return render_prompt(
            "implement_bootstrap",
            self.prompt_version,
            {
                "ticket_id": ticket_id,
                "ticket_text": ticket_text,
                "frozen_concept_path": self.concept_path,
                "frozen_guidelines_path": self.guidelines_path,
                "overview_path": str(self.folder.spec_tickets_overview_md),
                "epic_file_path": self._epic_file_path(epic_id),
                "pending_acceptance_dir": self._pending_dir_text(epic_id),
            },
            template_dir=self.template_dir,
        )

    def render_round(
        self, unit_id: str, ticket_text: str, context: RoundContext, epic_id: str
    ) -> str:
        prompt = render_prompt(
            "implement_round",
            self.prompt_version,
            {
                "ticket_id": unit_id,
                "ticket_text": ticket_text,
                "ledger": context.ledger,
                "previous_report": context.previous_report,
                "round_number": str(context.round_number),
                "max_rounds": str(context.max_rounds),
                "frozen_concept_path": self.concept_path,
                "frozen_guidelines_path": self.guidelines_path,
                "epic_file_path": self._epic_file_path(epic_id),
                "pending_acceptance_dir": self._pending_dir_text(epic_id),
            },
            template_dir=self.template_dir,
        )
        return self.with_human_resolution(prompt, context.human_resolution)

    @staticmethod
    def with_human_resolution(prompt: str, resolution: str | None) -> str:
        if resolution is None:
            return prompt
        return (
            f"{prompt}\n\n## Human resolution for a previous escalation on this unit:\n{resolution}"
        )

    def review_request(
        self,
        unit_id: str,
        text: str,
        changed_paths: list[Path],
        round_number: int,
        prior: ReviewFindings | None,
        report_md: str,
        decision: str | None,
    ) -> ReviewRequest:
        return ReviewRequest(
            unit_id=unit_id,
            text=text,
            changed_paths=changed_paths,
            adapter=self.reviewer,
            prompt_version=self.prompt_version,
            template_dir=self.template_dir,
            require_llm_review=self.require_llm_review,
            concept_path=self.concept_path,
            guidelines_path=self.guidelines_path,
            round_number=round_number,
            prior_findings=prior,
            resolution_report=report_md,
            blocking_severities=set(self.blocking_severities),
            decision=decision,
        )

    def gate_review(self, unit_id: str, ticket_text: str, test_paths: list[str]) -> ReviewCallable:
        """The objective-checks + reviewer gate of a ticket-like unit."""

        def review(
            round_number: int,
            prior: ReviewFindings | None,
            report_md: str,
            changed: list[Path],
            decision: str | None,
        ) -> GateResult:
            request = self.review_request(
                unit_id, ticket_text, changed, round_number, prior, report_md, decision
            )
            return run_review_gate(
                request,
                self.sandbox,
                test_paths=test_paths,
                checks=self.checks,
                require_tests_green=self.require_tests_green,
            )

        return review

    def ticket_unit(self, spec: TicketSpec, human_resolution: str | None) -> DialogueUnit:
        note = _REBUILD_NOTE if spec.id in self.rebuilt else ""
        review = self.gate_review(spec.id, spec.text + note, spec.test_paths)

        first_prompt = self.with_human_resolution(
            self._render_bootstrap(spec.id, spec.text, spec.epic) + note, human_resolution
        )
        return DialogueUnit(
            unit_id=spec.id,
            ticket_text=spec.text,
            first_prompt=first_prompt,
            round_prompt=lambda ctx: self.render_round(spec.id, spec.text, ctx, spec.epic),
            review=review,
            checks_pass=lambda: (
                not self.require_tests_green
                or run_objective_checks(self.sandbox, spec.test_paths, self.checks).all_passed
            ),
        )

    def persist(self, protected: Protected, record: Path) -> None:
        try:
            protected.persist(record)
        except OSError as exc:
            self.notify(
                f"warning: {record} cannot be written ({exc.strerror}); changes to the harness "
                "files would not be noticed if the run is killed during a call"
            )

    def guard_project(self) -> None:
        """While parallel sessions work in worktrees, the project's spec and
        input files must stay as they are (PBH-70)."""
        self.project_guard = Protected.take(self.folder.root, dirs=("spec",))
        self.persist(self.project_guard, guard_dir(self.folder.root) / "parallel.json")

    def tell_of_project_changes(self) -> None:
        if self.project_guard is None:
            return
        with _PROJECT_LOCK:
            changed = self.project_guard.restore(self.folder.journal_dir / "reverted" / "project")
        if changed:
            self.notify(
                "changes to the project's harness files while the parallel sessions ran were "
                f"undone, copies are in journal/reverted/: {', '.join(changed)}"
            )

    def release_project(self) -> None:
        self.tell_of_project_changes()
        self.project_guard = None
        (guard_dir(self.folder.root) / "parallel.json").unlink(missing_ok=True)

    def rel(self, path: Path) -> str:
        return path.relative_to(self.folder.root).as_posix()

    def decision_key(self, unit_id: str) -> str:
        basis = self.bases.get(ticket_of_unit(unit_id))
        return f"{basis}:{set_aside_count(self.folder)}"

    def blocking(self, findings: list[Finding]) -> list[Finding]:
        return [f for f in findings if f.is_unresolved and f.severity in self.blocking_severities]

    def record_unit(self, unit_id: str, outcome: DialogueOutcome) -> None:
        # the unit's work is in the project: an earlier attempt's code is outdated
        clear_kept_code(self.folder, unit_id)
        record_progress(
            self.folder,
            ProgressEntry(
                timestamp=self.clock.now(),
                ticket=unit_id,
                summary=outcome.summary,
                deviations=outcome.report.deviations if outcome.report else [],
                frozen_version=self.frozen_version,
                rounds=outcome.rounds,
                basis=self.bases.get(unit_id),
            ),
        )

    def session_view(self, root: Path) -> Self:
        """This stage working inside `root` — a parallel session's worktree
        (PBH-6): the sandbox, the agent's working directory and the reviewer
        are rooted there, while journal and spec writes still go to the
        project folder. What `run()`
        learned about the project is shared with this stage."""
        rooted = getattr(self.reviewer, "with_root", None)
        linked = self._linked_into(root)
        # an in-container reviewer needs the same mounts
        shared = {"read_only": linked} if linked else {}
        return replace(
            self,
            sandbox=self.sandbox.for_root(root, read_only=linked),
            reviewer=rooted(root, **shared) if callable(rooted) else self.reviewer,
            work_root=root,
            parallel_implementation_enabled=False,
            # only a sequential take-over fills it
            code_elsewhere=set[str](),
        )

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
