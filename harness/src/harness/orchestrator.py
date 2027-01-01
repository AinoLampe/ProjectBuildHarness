"""Orchestrator state machine: `concept -> guidelines -> freeze -> tickets ->
implement` (concept §2, §5). The orchestrator does not "think" — it
sequences stages and applies, *around* each one, model routing, prompt
rendering, gates, recording, and budget tracking.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from harness.adapters.claude_cli import UsageLimitReached
from harness.adapters.coding import CodingAgentAdapter, InspectorAdapter
from harness.adapters.text import (
    TextStageAdapter,
)
from harness.approvals import Approvals
from harness.artifacts import stage_artifacts
from harness.budget import BudgetGuard
from harness.completion import (
    finish_set_aside,
    set_aside_results,
)
from harness.config import HarnessConfig, ModelRoute
from harness.contracts import InterviewAnswers, InterviewRound
from harness.core.clock import Clock, archive_stamp
from harness.core.errors import (
    AdapterError,
    EscalationRequired,
    SandboxSetupError,
    StageError,
)
from harness.core.hashing import sha256_bytes
from harness.drift import ADD_TICKETS, GapTickets, is_open, latest_drift
from harness.folder import ProjectFolder
from harness.gates import GateIO, GatePolicy
from harness.increments import SpecArchive
from harness.journal import (
    DecisionRecord,
    RunLogEntry,
    append_run_log,
    begin_run,
    open_escalations,
    read_decisions,
    record_decision,
)
from harness.models_catalog import max_output_tokens
from harness.phases import (
    later_phase_waits,
    left_over_warning,
    load_phasing,
)
from harness.protected import check_interrupted
from harness.recording import (
    LazyInspector,
    RecordingCodingAdapter,
    RecordingInspector,
    RecordingReviewerAdapter,
    RecordingTextAdapter,
)
from harness.sandbox import Sandbox
from harness.stages.concept import ConceptStage
from harness.stages.guidelines import GuidelinesStage
from harness.stages.implement import ImplementStage
from harness.stages.requirements import RequirementsStage
from harness.stages.review import ReviewerAdapter
from harness.stages.survey import SurveyStage, read_survey_mode
from harness.stages.tickets import TicketsStage
from harness.workspace import ProjectNotReady

_BACKEND_DECISION_PREFIX = "runtime.backend: "


def _no_op_warning(message: str) -> None:
    return None


@dataclass(frozen=True)
class OrchestratorResult:
    completed_stages: list[str]
    halted: bool
    halt_reason: str | None
    # Non-fatal findings surfaced after a successful run — currently just
    # the final acceptance pass's drift report (T-410), if any.
    warnings: list[str] = field(default_factory=list[str])
    # the class of the error behind `setup_error`
    problem: str | None = None


def _ignore_stage(_stage: str, _event: str) -> None:
    return None


def _halted(
    completed: list[str], reason: str, warnings: list[str], *, problem: str | None = None
) -> OrchestratorResult:
    return OrchestratorResult(
        completed_stages=completed,
        halted=True,
        halt_reason=reason,
        warnings=warnings,
        problem=problem,
    )


@dataclass
class Orchestrator:
    folder: ProjectFolder
    config: HarnessConfig
    clock: Clock
    concept_adapter: TextStageAdapter
    guidelines_adapter: TextStageAdapter
    tickets_adapter: TextStageAdapter
    coding_adapter: CodingAgentAdapter
    reviewer_adapter: ReviewerAdapter
    sandbox: Sandbox
    gate_io: GateIO
    ask_user: Callable[[InterviewRound], InterviewAnswers]
    budget_guard: BudgetGuard
    on_warning: Callable[[str], None] = field(default=_no_op_warning)
    # Informational notices (e.g. "starting increment inc-0002"), T-620.
    on_notice: Callable[[str], None] = field(default=_no_op_warning)
    # reports "start" and "end" of each stage of a run
    on_stage: Callable[[str, str], None] = field(default=_ignore_stage)
    # Read-only agent for the Stage 0 survey (T-610); falls back to the
    # reviewer adapter when it can `inspect()`.
    inspector_adapter: InspectorAdapter | None = None
    # Text adapter for Stage 0a when `models.requirements` names its own
    # route; `None` falls back to the concept adapter.
    requirements_adapter: TextStageAdapter | None = None

    def __post_init__(self) -> None:
        begin_run()  # its budget guard counts from zero (PBH-66)

    def run(self) -> OrchestratorResult:
        """Run the pipeline. In subscription mode a hit usage/rate limit is not
        a failure: the run pauses cleanly (completed work is already on disk)
        and the next `harness run` resumes where it stopped (PBH-15)."""
        completed: list[str] = []
        # before this run writes anything itself (PBH-70)
        stamp = archive_stamp(self.clock.now())
        if changed := check_interrupted(self.folder.root, stamp):
            return _halted(completed, "not_ready", [changed])
        self._record_backend()
        try:
            return self._run_stages(completed)
        except UsageLimitReached as limit:
            return self._pause_for_usage_limit(limit, completed)
        except AdapterError as problem:
            # PBH-42: the call gave no answer to judge; finished work and
            # review rounds are on disk and the next run retries
            return _halted(completed, "call_failed", [str(problem)])
        except (ProjectNotReady, SandboxSetupError) as problem:
            # PBH-40: nothing was judged and no review round is recorded, so
            # the next `harness run` simply retries
            return _halted(completed, "setup_error", [str(problem)], problem=type(problem).__name__)

    def _record_backend(self) -> None:
        """Journal the chosen backend whenever it differs from the last
        recorded one (the implicit default is `api`), PBH-3."""
        current = self.config.runtime.backend
        previous = "api"
        for decision in read_decisions(self.folder):
            if decision.resolution.startswith(_BACKEND_DECISION_PREFIX):
                previous = decision.resolution.removeprefix(_BACKEND_DECISION_PREFIX).split()[0]
        if current == previous:
            return
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict="the runtime backend differs from the previous run",
                resolution=f"{_BACKEND_DECISION_PREFIX}{current} (was {previous})",
                reasoning=(
                    "subscription mode runs every stage through the `claude` CLI on the user's "
                    "Claude login, with informational (not enforced) USD accounting; api mode "
                    "calls the Anthropic API for text stages and enforces the USD budget"
                ),
            ),
        )

    def _pause_for_usage_limit(
        self, limit: UsageLimitReached, completed: list[str]
    ) -> OrchestratorResult:
        when = f"resets {limit.resets_at}" if limit.resets_at else "reset time unknown"
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict=f"Claude subscription {limit.kind} limit reached",
                resolution=f"run paused ({when}); re-run `harness run` to resume",
                reasoning=(
                    "a subscription limit is not a failure: finished stages and units are "
                    "kept on disk and the idempotent run continues from there"
                ),
            ),
        )
        return _halted(completed, "usage_limit", [str(limit)])

    def _run_stages(self, completed: list[str]) -> OrchestratorResult:
        finish_set_aside(self.folder)
        try:
            self._archive.ensure_increment()
        except EscalationRequired as exc:
            return _halted(completed, "escalation", [str(exc)])

        artifacts = stage_artifacts(self.folder)
        with self._reported("requirements", completed):
            self._approvals.ensure_stage_gated(
                "requirements",
                artifacts["requirements"].gate,
                self.config.gates.requirements,
                self._generate_requirements,
            )

        with self._reported("survey", completed):
            self._ensure_survey()

        with self._reported("concept", completed):
            self._approvals.ensure_stage_gated(
                "concept",
                artifacts["concept"].gate,
                self.config.gates.concept,
                self._generate_concept,
            )

        with self._reported("guidelines", completed):
            self._approvals.ensure_stage_gated(
                "guidelines",
                artifacts["guidelines"].gate,
                self.config.gates.guidelines,
                self._generate_guidelines,
                before_gate=lambda: self._approvals.settle_concept_change(
                    self._generate_guidelines
                ),
            )

        with self._reported("freeze", completed):
            version = self._archive.ensure_frozen()

        with self._reported("tickets", completed):
            self._approvals.ensure_stage_gated(
                "tickets",
                artifacts["tickets"].gate,
                self.config.gates.tickets,
                lambda feedback: self._generate_tickets(feedback, version),
            )

        self.on_stage("implement", "start")
        try:
            warnings = self._run_implement(version)
        except EscalationRequired as exc:
            # T-530: a clean halt, not a traceback — the caller (CLI) prints
            # this and points at `harness resolve` / `harness status`.
            return _halted(completed, "escalation", [str(exc)])
        # parallel mode goes on past an escalated unit and returns: that run
        # needs the user just as much (the drift question has no ticket)
        # without a warning, an open record is a leftover that blocked nothing
        if (
            warnings
            and self.config.implementation.parallel_active
            and any(e.ticket for e in open_escalations(self.folder))
        ):
            return _halted(completed, "escalation", warnings)
        completed.append("implement")
        self.on_stage("implement", "end")

        if self.config.implementation.phasing != "single" and not later_phase_waits(self.folder):
            left_over = left_over_warning(self.folder)
            if left_over is not None:
                warnings.append(left_over)

        # an unanswered difference ends the run with its warning, not the boundary
        if not is_open(latest_drift(self.folder)) and self._should_stop_at_phase_boundary():
            return _halted(completed, "phase_boundary", warnings)

        return OrchestratorResult(
            completed_stages=completed, halted=False, halt_reason=None, warnings=warnings
        )

    @contextmanager
    def _reported(self, stage: str, completed: list[str]) -> Generator[None]:
        self.on_stage(stage, "start")
        yield
        completed.append(stage)
        self.on_stage(stage, "end")

    @property
    def _archive(self) -> SpecArchive:
        # built on each use: the callbacks can be replaced after construction
        return SpecArchive(self.folder, self.clock, self.on_notice)

    @property
    def _approvals(self) -> Approvals:
        return Approvals(
            self.folder, self.config, self.clock, self.gate_io, self.on_notice, self._archive
        )

    def invalidate_from(self, stage: str) -> None:
        """`harness run --from <stage>`: see `SpecArchive.invalidate_from`."""
        self._archive.invalidate_from(stage)

    def _should_stop_at_phase_boundary(self) -> bool:
        if self.config.implementation.phasing == "single":
            return False  # no phase boundary exists in single-phase mode (T-620)
        if self.config.gates.phase_boundary != "stop":
            return False
        if not later_phase_waits(self.folder):
            return False  # the last phase ends the build like a single one (PBH-60)
        return load_phasing(self.folder).stop_after_active_phase

    def _wrap_text_adapter(
        self, inner: TextStageAdapter, *, stage: str, route: ModelRoute
    ) -> TextStageAdapter:
        """Budget-track and run-log `inner`. The headroom check prices the
        route's real `max_tokens` (unset: the model's maximum). The survey
        and reviewer paths are agent calls with self-reported cost and stay
        outside this check (T-510, T-710)."""
        return RecordingTextAdapter(
            inner,
            self.budget_guard,
            route.model,
            stage,
            self.folder,
            self.clock,
            max_output_tokens=route.max_tokens
            or max_output_tokens(route.model, subscription=self.config.subscription_mode),
            on_warning=self.on_warning,
            provider="claude-code" if self.config.subscription_mode else "anthropic",
            effort=route.effort,
        )

    def _record_stage_artifacts(self, stage: str, outputs: list[Path]) -> None:
        hashes = {
            path.relative_to(self.folder.root).as_posix(): sha256_bytes(path.read_bytes())
            for path in outputs
            if path.is_file()
        }
        append_run_log(
            self.folder,
            RunLogEntry(
                timestamp=self.clock.now(),
                stage=stage,
                provider_or_agent="-",
                model="-",
                prompt_template="-",
                prompt_version="-",
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                wall_time_s=0.0,
                artifact_hashes=hashes,
                event="stage_artifacts",
            ),
        )

    def _survey_policy(self) -> GatePolicy:
        """The survey gate is skipped for a greenfield folder (T-610)."""
        if read_survey_mode(self.folder) == "greenfield":
            return "auto_approve"
        return self.config.gates.survey

    def _ensure_survey(self) -> None:
        self._approvals.ensure_stage_gated(
            "survey",
            stage_artifacts(self.folder)["survey"].gate,
            self._survey_policy,
            self._generate_survey,
        )

    def rerun_survey(self) -> None:
        """`harness survey`: move the previous survey aside (never delete)
        and run Stage 0 again."""
        version = f"manual-{archive_stamp(self.clock.now())}"
        self._archive.move_stages_aside(version, ["survey"])
        self._ensure_survey()

    def _resolve_inspector(self) -> InspectorAdapter:
        if self.inspector_adapter is not None:
            return self.inspector_adapter
        if isinstance(self.reviewer_adapter, InspectorAdapter):
            return self.reviewer_adapter
        raise StageError(
            "the project survey needs a read-only agent: configure `inspector_adapter` "
            "(an existing project cannot be surveyed without one)"
        )

    def _generate_survey(self, feedback: str | None) -> None:
        route = self.config.models.survey or self.config.models.review
        stage = SurveyStage(
            folder=self.folder,
            clock=self.clock,
            mode=self.config.project.mode,
            prompt_version=self.config.prompts.version,
            template_dir=self.config.prompts.template_dir,
            regeneration_feedback=feedback,
            warn=self.on_warning,
        )
        # the inspector is only resolved (and so only required) when the
        # survey actually has to call a model
        inspector = LazyInspector(
            lambda: RecordingInspector(
                self._resolve_inspector(),
                route.model,
                self.folder,
                self.clock,
                self.budget_guard,
                effort=route.effort,
            )
        )
        stage.run(self.folder, inspector)
        self._record_stage_artifacts("survey", stage.outputs)

    def _generate_requirements(self, feedback: str | None) -> None:
        route = self.config.models.requirements or self.config.models.concept
        adapter = self._wrap_text_adapter(
            self.requirements_adapter or self.concept_adapter, stage="requirements", route=route
        )
        stage = RequirementsStage(
            folder=self.folder,
            clock=self.clock,
            mode=self.config.requirements.mode,
            prompt_version=self.config.prompts.version,
            template_dir=self.config.prompts.template_dir,
            regeneration_feedback=feedback,
            concept_draft=self.config.concept_draft_path(self.folder),
        )
        stage.run(self.folder, adapter)
        self._record_stage_artifacts("requirements", stage.outputs)

    def _generate_concept(self, feedback: str | None) -> None:
        adapter = self._wrap_text_adapter(
            self.concept_adapter, stage="concept", route=self.config.models.concept
        )
        stage = ConceptStage(
            folder=self.folder,
            max_rounds=self.config.brainstorm.max_rounds,
            ask_user=self.ask_user,
            regeneration_feedback=feedback,
            prompt_version=self.config.prompts.version,
            template_dir=self.config.prompts.template_dir,
            phasing_policy=self.config.implementation.phasing,
            clock=self.clock,
            on_warning=self.on_warning,
            on_notice=self.on_notice,
            concept_draft=self.config.concept_draft_path(self.folder),
        )
        stage.run(self.folder, adapter)
        self._record_stage_artifacts("concept", stage.outputs)

    def _generate_guidelines(self, feedback: str | None) -> None:
        adapter = self._wrap_text_adapter(
            self.guidelines_adapter, stage="guidelines", route=self.config.models.guidelines
        )
        stage = GuidelinesStage(
            folder=self.folder,
            clock=self.clock,
            regeneration_feedback=feedback,
            prompt_version=self.config.prompts.version,
            template_dir=self.config.prompts.template_dir,
        )
        stage.run(self.folder, adapter)
        self._record_stage_artifacts("guidelines", stage.outputs)

    def _generate_tickets(self, feedback: str | None, frozen_version: str) -> None:
        adapter = self._wrap_text_adapter(
            self.tickets_adapter, stage="tickets", route=self.config.models.tickets
        )
        stage = TicketsStage(
            folder=self.folder,
            frozen_version=frozen_version,
            clock=self.clock,
            regeneration_feedback=feedback,
            prompt_version=self.config.prompts.version,
            template_dir=self.config.prompts.template_dir,
        )
        # new tickets: whatever was done for earlier ones does not count (PBH-38)
        version = f"rebuild-{archive_stamp(self.clock.now(), microseconds=True)}"
        destination = self.folder.spec_invalidated_dir / version
        if set_aside_results(self.folder, destination, new_tickets=True):
            self.on_notice(
                "the tickets are written anew, so all of them are implemented again; "
                f"earlier results are in spec/.invalidated/{version}/"
            )
        stage.run(self.folder, adapter)
        self._record_stage_artifacts("tickets", stage.outputs)

    def _add_confirmed_tickets(self, frozen_version: str) -> None:
        """PBH-44: the user asked for tickets for what the final check missed."""
        drift = latest_drift(self.folder)
        if drift is None or drift.chosen is None or drift.chosen.action != ADD_TICKETS:
            return
        adapter = self._wrap_text_adapter(
            self.tickets_adapter, stage="tickets", route=self.config.models.tickets
        )
        epic = GapTickets(
            self.folder,
            frozen_version,
            self.clock,
            adapter,
            self.config.prompts.version,
            self.config.prompts.template_dir,
        ).run(drift)
        self.on_notice(f"wrote additional tickets for the missing requirements as {epic}")

    def _run_implement(self, frozen_version: str) -> list[str]:
        self._add_confirmed_tickets(frozen_version)
        coding_adapter = RecordingCodingAdapter(
            self.coding_adapter,
            self.config.models.implement.model,
            self.folder,
            self.clock,
            self.budget_guard,
            effort=self.config.models.implement.effort,
        )
        reviewer_adapter = RecordingReviewerAdapter(
            self.reviewer_adapter,
            self.config.models.review.model,
            self.folder,
            self.clock,
            self.budget_guard,
            effort=self.config.models.review.effort,
        )
        proposals_inspector: InspectorAdapter | None = None
        if isinstance(self.reviewer_adapter, InspectorAdapter):
            proposals_inspector = RecordingInspector(
                self.reviewer_adapter,
                self.config.models.review.model,
                self.folder,
                self.clock,
                self.budget_guard,
                stage="implement",
                template="review_proposals",
                effort=self.config.models.review.effort,
            )
        draft = self.config.concept_draft_path(self.folder)
        stage = ImplementStage(
            folder=self.folder,
            frozen_version=frozen_version,
            clock=self.clock,
            sandbox=self.sandbox,
            reviewer=reviewer_adapter,
            max_review_rounds=self.config.implementation.max_review_rounds,
            blocking_severities=tuple(self.config.implementation.blocking_severities),
            proposals_inspector=proposals_inspector,
            prompt_version=self.config.prompts.version,
            template_dir=self.config.prompts.template_dir,
            require_tests_green=self.config.implementation.review.require_tests_green,
            require_llm_review=self.config.implementation.review.require_llm_review,
            epics_acceptance_tests=self.config.implementation.epics.acceptance_tests,
            parallel_implementation_enabled=(
                self.config.implementation.parallel_implementation_enabled
            ),
            max_parallel_sessions=self.config.implementation.max_parallel_sessions,
            parallel_link_paths=tuple(self.config.implementation.parallel_link_paths),
            budget=self.budget_guard,
            notify=self.on_warning,
            input_files=(draft,) if draft is not None else (),
            session_reserve_usd=self.config.budget.session_reserve_usd,
        )
        result = stage.run(self.folder, coding_adapter)
        return result.blocking_questions
