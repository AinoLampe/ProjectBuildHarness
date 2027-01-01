"""Orchestrator state machine: `concept -> guidelines -> freeze -> tickets ->
implement` (concept §2, §5). The orchestrator does not "think" — it
sequences stages and applies, *around* each one, model routing, prompt
rendering, gates, recording, and budget tracking.
"""

import hashlib
import shutil
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

import yaml

from harness.adapters.claude_cli import UsageLimitReached
from harness.adapters.coding import AgentResult, CodingAgentAdapter, InspectorAdapter
from harness.adapters.text import (
    GenerationResult,
    TextStageAdapter,
    TokenUsage,
    compose_message,
)
from harness.budget import BudgetGuard, estimate_tokens_from_text
from harness.completion import (
    approval_state,
    edited_since,
    finish_set_aside,
    set_aside_results,
    stage_steps,
    unfinished_stages,
)
from harness.concept_change import (
    ConceptChange,
    approval_text,
    concept_hash,
    drop_change,
    keep_concept_instruction,
    read_change,
    without_header,
    write_change,
)
from harness.config import HarnessConfig, ModelRoute
from harness.contracts import InterviewAnswers, InterviewRound
from harness.core.clock import Clock
from harness.core.errors import (
    AdapterError,
    AgentCallFailed,
    AnswerTruncated,
    BudgetExceeded,
    EscalationRequired,
    GateRejected,
    SandboxSetupError,
    StageError,
)
from harness.drift import ADD_TICKETS, GapTickets, is_open, latest_drift
from harness.folder import ProjectFolder, content_hash
from harness.freeze import freeze_spec, latest_version, read_frozen
from harness.gates import ApprovalRequest, GateIO, GatePolicy, apply_gate
from harness.journal import (
    DecisionRecord,
    GateOutcome,
    IncrementRecord,
    RunLogEntry,
    active_increment,
    append_run_log,
    begin_run,
    edited_before_rerun,
    latest_gate_outcome,
    next_increment_id,
    open_escalations,
    read_decisions,
    read_increment,
    record_decision,
    record_gate_outcome,
    set_edited_before_rerun,
    stage_files,
    write_increment,
)
from harness.models_catalog import max_output_tokens
from harness.phases import later_phase_waits, left_over_warning
from harness.protected import check_interrupted
from harness.sandbox import Sandbox
from harness.stages.concept import (
    ConceptStage,
    check_phasing,
    phasing_notice,
    sync_phasing,
)
from harness.stages.guidelines import GuidelinesStage, sync_checks_yaml
from harness.stages.implement import ImplementStage
from harness.stages.requirements import RequirementsStage
from harness.stages.review import ReviewerAdapter, ReviewerVerdictLike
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


def _sha256_bytes_file(path: Path) -> str:
    """Hash a file's raw bytes — used for run.log's informational
    stage-artifact record, which may include binary outputs (`tickets.zip`)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class _RecordingTextAdapter:
    """Wraps a `TextStageAdapter` to budget-track *and* run-log every call
    (T-310): one `RunLogEntry` per `generate()`, plus a `"budget_warning"`
    event entry the first time cumulative spend crosses `warn_at_usd`."""

    inner: TextStageAdapter
    guard: BudgetGuard
    model: str
    stage: str
    folder: ProjectFolder
    clock: Clock
    # the stage's output ceiling, configured or the model's maximum: the worst
    # case the pre-call headroom check prices (T-370, T-710)
    max_output_tokens: int
    on_warning: Callable[[str], None] = field(default=_no_op_warning)
    # what the run log names as the provider/agent behind the calls
    provider: str = "anthropic"
    effort: str | None = None

    def generate(
        self,
        prompt: str,
        files: dict[str, str],
        *,
        template_name: str = "",
        template_version: str = "",
    ) -> GenerationResult:
        est_input_tokens = estimate_tokens_from_text(compose_message(prompt, files))
        self.guard.check_headroom(
            self.model,
            est_input_tokens=est_input_tokens,
            max_output_tokens=self.max_output_tokens,
        )

        start = time.perf_counter()
        try:
            result = self.inner.generate(
                prompt, files, template_name=template_name, template_version=template_version
            )
        except AnswerTruncated as cut:
            self._account(
                TokenUsage(cut.input_tokens, cut.output_tokens),
                cut.cost_usd,
                time.perf_counter() - start,
                template_name,
                template_version,
            )
            raise
        self._account(
            result.usage,
            result.cost_usd,
            time.perf_counter() - start,
            template_name,
            template_version,
        )
        return result

    def _account(
        self,
        usage: TokenUsage,
        reported_cost_usd: float | None,
        elapsed: float,
        template_name: str,
        template_version: str,
    ) -> None:
        """Run-log one paid call and count its cost, also if it now exceeds
        the budget."""

        def log(cost_usd: float) -> None:
            append_run_log(
                self.folder,
                RunLogEntry(
                    timestamp=self.clock.now(),
                    stage=self.stage,
                    provider_or_agent=self.provider,
                    model=self.model,
                    effort=self.effort,
                    prompt_template=template_name,
                    prompt_version=template_version,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    estimated_cost_usd=cost_usd,
                    wall_time_s=elapsed,
                ),
            )

        try:
            if not self.guard.enforcing and reported_cost_usd is not None:
                # subscription mode: the CLI's own reported cost, as information
                usage_result = self.guard.record_direct_cost(self.stage, reported_cost_usd)
            else:
                usage_result = self.guard.record_usage(
                    self.model,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                )
        except BudgetExceeded as over:
            log(over.cost_usd)  # it was paid for
            raise
        log(usage_result.cost_usd)
        if usage_result.warned:
            message = (
                f"budget warning: cumulative spend ${usage_result.total_spent_usd:.4f} "
                f"has crossed the warn threshold"
            )
            self.on_warning(message)
            append_run_log(
                self.folder,
                RunLogEntry(
                    timestamp=self.clock.now(),
                    stage=self.stage,
                    provider_or_agent=self.provider,
                    model=self.model,
                    prompt_template="-",
                    prompt_version="-",
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=0.0,
                    wall_time_s=0.0,
                    event="budget_warning",
                ),
            )


def _record_failed_call(
    folder: ProjectFolder,
    clock: Clock,
    guard: BudgetGuard,
    failed: AgentCallFailed,
    stage: str,
    model: str,
    start: float,
    effort: str | None,
) -> None:
    """Run-log a failed agent call and count what it cost."""
    append_run_log(
        folder,
        RunLogEntry(
            timestamp=clock.now(),
            stage=stage,
            provider_or_agent="claude-code",
            model=model,
            effort=effort,
            prompt_template="failed_call",
            prompt_version="-",
            input_tokens=failed.input_tokens,
            output_tokens=failed.output_tokens,
            estimated_cost_usd=failed.cost_usd,
            wall_time_s=time.perf_counter() - start,
        ),
    )
    guard.record_direct_cost(f"{stage}.failed_call", failed.cost_usd)


@dataclass
class _RecordingCodingAdapter:
    """Wraps a `CodingAgentAdapter` to run-log each `run()` call and route
    its self-reported cost into the same `BudgetGuard` ledger as the text
    stages (T-510; previously tracked in run.log only — see DECISIONS.md
    T-220/T-310 for why this couldn't just reuse the rate-table path)."""

    inner: CodingAgentAdapter
    model: str
    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    effort: str | None = None

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        self.guard.ensure_not_exceeded()
        start = time.perf_counter()
        try:
            result = self.inner.run(workdir, prompt, sandbox)
        except AgentCallFailed as failed:
            _record_failed_call(
                self.folder,
                self.clock,
                self.guard,
                failed,
                "implement",
                self.model,
                start,
                self.effort,
            )
            raise
        elapsed = time.perf_counter() - start
        append_run_log(
            self.folder,
            RunLogEntry(
                timestamp=self.clock.now(),
                stage="implement",
                provider_or_agent="claude-code",
                model=self.model,
                effort=self.effort,
                prompt_template="implement_bootstrap",
                prompt_version="-",
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                estimated_cost_usd=result.cost_usd,
                wall_time_s=elapsed,
            ),
        )
        self.guard.record_direct_cost("implement.run", result.cost_usd)
        return result


@dataclass
class _RecordingReviewerAdapter:
    """Wraps a `ReviewerAdapter` to run-log each `review()` call and route
    its real `cost_usd` (from the CLI envelope, T-650) into the same
    `BudgetGuard` ledger (T-510)."""

    inner: ReviewerAdapter
    model: str
    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    effort: str | None = None

    def with_root(
        self, root: Path, *, read_only: Sequence[Path] = ()
    ) -> "_RecordingReviewerAdapter":
        """The same recording, reviewing inside another root (a parallel
        session's worktree, PBH-6). An inner adapter without `with_root`
        is shared as is."""
        rooted = getattr(self.inner, "with_root", None)
        shared = {"read_only": read_only} if read_only else {}
        inner = cast("ReviewerAdapter", rooted(root, **shared)) if callable(rooted) else self.inner
        return replace(self, inner=inner)

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewerVerdictLike:
        self.guard.ensure_not_exceeded()
        start = time.perf_counter()
        try:
            result = self.inner.review(ticket, diff_paths, criteria, objective_results, prompt)
        except AgentCallFailed as failed:
            _record_failed_call(
                self.folder,
                self.clock,
                self.guard,
                failed,
                "implement",
                self.model,
                start,
                self.effort,
            )
            raise
        elapsed = time.perf_counter() - start
        usage = getattr(result, "usage", None)
        input_tokens = usage.input_tokens if usage is not None else 0
        output_tokens = usage.output_tokens if usage is not None else 0
        reviewer_cost = getattr(result, "cost_usd", 0.0)
        append_run_log(
            self.folder,
            RunLogEntry(
                timestamp=self.clock.now(),
                stage="implement",
                provider_or_agent="claude-code",
                model=self.model,
                effort=self.effort,
                prompt_template="review_gate",
                prompt_version="-",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost_usd=reviewer_cost,
                wall_time_s=elapsed,
            ),
        )
        self.guard.record_direct_cost(f"implement.review:{ticket}", reviewer_cost)
        return result


@dataclass
class _RecordingInspector:
    """Wraps an `InspectorAdapter` to run-log each `inspect()` call under
    stage `survey` and route its self-reported cost into the budget ledger
    (T-610)."""

    inner: InspectorAdapter
    model: str
    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    stage: str = "survey"
    template: str = "survey_summarise"
    effort: str | None = None

    def inspect(self, prompt: str) -> AgentResult:
        self.guard.ensure_not_exceeded()
        start = time.perf_counter()
        try:
            result = self.inner.inspect(prompt)
        except AgentCallFailed as failed:
            _record_failed_call(
                self.folder,
                self.clock,
                self.guard,
                failed,
                self.stage,
                self.model,
                start,
                self.effort,
            )
            raise
        elapsed = time.perf_counter() - start
        append_run_log(
            self.folder,
            RunLogEntry(
                timestamp=self.clock.now(),
                stage=self.stage,
                provider_or_agent="claude-code",
                model=self.model,
                effort=self.effort,
                prompt_template=self.template,
                prompt_version="-",
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                estimated_cost_usd=result.cost_usd,
                wall_time_s=elapsed,
            ),
        )
        self.guard.record_direct_cost(self.stage, result.cost_usd)
        return result


class _LazyInspector:
    def __init__(self, factory: Callable[[], InspectorAdapter]) -> None:
        self._factory = factory

    def inspect(self, prompt: str) -> AgentResult:
        return self._factory().inspect(prompt)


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
        stamp = self.clock.now().strftime("%Y%m%dT%H%M%SZ")
        if changed := check_interrupted(self.folder.root, stamp):
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="not_ready",
                warnings=[changed],
            )
        self._record_backend()
        try:
            return self._run_stages(completed)
        except UsageLimitReached as limit:
            return self._pause_for_usage_limit(limit, completed)
        except AdapterError as problem:
            # PBH-42: the call gave no answer to judge; finished work and
            # review rounds are on disk and the next run retries
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="call_failed",
                warnings=[str(problem)],
            )
        except (ProjectNotReady, SandboxSetupError) as problem:
            # PBH-40: nothing was judged and no review round is recorded, so
            # the next `harness run` simply retries
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="setup_error",
                warnings=[str(problem)],
                problem=type(problem).__name__,
            )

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
        return OrchestratorResult(
            completed_stages=completed,
            halted=True,
            halt_reason="usage_limit",
            warnings=[str(limit)],
        )

    def _run_stages(self, completed: list[str]) -> OrchestratorResult:
        finish_set_aside(self.folder)
        try:
            self._ensure_increment()
        except EscalationRequired as exc:
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="escalation",
                warnings=[str(exc)],
            )

        with self._reported("requirements", completed):
            self._ensure_stage_gated(
                "requirements",
                self.folder.spec_requirements_normalised_md,
                self.config.gates.requirements,
                self._generate_requirements,
            )

        with self._reported("survey", completed):
            self._ensure_survey()

        with self._reported("concept", completed):
            self._ensure_stage_gated(
                "concept",
                self.folder.spec_concept_md,
                self.config.gates.concept,
                self._generate_concept,
            )

        with self._reported("guidelines", completed):
            self._ensure_stage_gated(
                "guidelines",
                self.folder.spec_guidelines_md,
                self.config.gates.guidelines,
                self._generate_guidelines,
                before_gate=self._settle_concept_change,
            )

        with self._reported("freeze", completed):
            version = self._ensure_frozen()

        with self._reported("tickets", completed):
            self._ensure_stage_gated(
                "tickets",
                self.folder.spec_tickets_dir / "000-overview.md",
                self.config.gates.tickets,
                lambda feedback: self._generate_tickets(feedback, version),
            )

        self.on_stage("implement", "start")
        try:
            warnings = self._run_implement(version)
        except EscalationRequired as exc:
            # T-530: a clean halt, not a traceback — the caller (CLI) prints
            # this and points at `harness resolve` / `harness status`.
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="escalation",
                warnings=[str(exc)],
            )
        # parallel mode goes on past an escalated unit and returns: that run
        # needs the user just as much (the drift question has no ticket)
        # without a warning, an open record is a leftover that blocked nothing
        if (
            warnings
            and self.config.implementation.parallel_active
            and any(e.ticket for e in open_escalations(self.folder))
        ):
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="escalation",
                warnings=warnings,
            )
        completed.append("implement")
        self.on_stage("implement", "end")

        if self.config.implementation.phasing != "single" and not later_phase_waits(self.folder):
            left_over = left_over_warning(self.folder)
            if left_over is not None:
                warnings.append(left_over)

        # an unanswered difference ends the run with its warning, not the boundary
        if not is_open(latest_drift(self.folder)) and self._should_stop_at_phase_boundary():
            return OrchestratorResult(
                completed_stages=completed,
                halted=True,
                halt_reason="phase_boundary",
                warnings=warnings,
            )

        return OrchestratorResult(
            completed_stages=completed, halted=False, halt_reason=None, warnings=warnings
        )

    @contextmanager
    def _reported(self, stage: str, completed: list[str]) -> Generator[None]:
        self.on_stage(stage, "start")
        yield
        completed.append(stage)
        self.on_stage(stage, "end")

    def _ensure_increment(self) -> IncrementRecord:
        """Every run belongs to exactly one increment, identified by the
        content hash of `requirements.md` (T-620): none yet -> `inc-0001`;
        same hash -> continue; changed hash -> archive the previous spec and
        start the next increment (refused while an escalation is open)."""
        requirements_hash = _sha256_text(self.folder.read_text(self.folder.requirements_md) or "")
        current = read_increment(self.folder)
        if current is None:
            record = IncrementRecord(
                id=next_increment_id(self.folder),
                requirements_sha256=requirements_hash,
                started_at=self.clock.now(),
            )
            write_increment(self.folder, record)
            self.on_notice(f"starting increment {record.id}")
            return record
        if current.requirements_sha256 == requirements_hash:
            return current
        return self._start_new_increment(current, requirements_hash)

    def _start_new_increment(self, old: IncrementRecord, new_hash: str) -> IncrementRecord:
        pending = open_escalations(self.folder)
        if pending:
            listing = "; ".join(f"[{e.kind}] {e.ticket or 'run'}" for e in pending)
            raise EscalationRequired(
                "requirements.md changed, but open escalation(s) must be resolved before a new "
                f"increment can start: {listing} (use `harness resolve`)"
            )
        archive = self.folder.spec_history_increment_dir(old.id)
        spec, journal = self.folder.spec_dir, self.folder.journal_dir
        for path in (
            spec / "concept.md",
            spec / "guidelines.md",
            spec / "open-questions.md",
            spec / "interview.json",
            spec / "phasing.yaml",
            spec / "project-state.md",
            spec / "project-state.json",
            spec / "requirements-normalised.md",
            spec / "requirements-normalised.json",
            spec / "checks.yaml",
            self.folder.spec_tickets_dir,
            self.folder.root / "tickets.zip",
            self.folder.spec_lock_dir,
            journal / "build.json",
            journal / "concept-change.json",
            journal / "edited-before-rerun.json",
            journal / "PROGRESS.md",
            journal / "progress.json",
            journal / "tickets",
            journal / "epics",
        ):
            self._move_into(archive, path, path.relative_to(self.folder.root).as_posix())
        archived = old.model_copy(update={"status": "archived"})
        self.folder.write_json_atomic(archive / "increment.json", archived.model_dump(mode="json"))
        new = IncrementRecord(
            id=next_increment_id(self.folder),
            requirements_sha256=new_hash,
            started_at=self.clock.now(),
        )
        write_increment(self.folder, new)
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict="requirements.md changed since the previous increment",
                resolution=f"requirements changed: increment {new.id} started, {old.id} archived",
                reasoning=(
                    "a changed requirements document is a new increment (concept §1); the "
                    f"previous spec is archived under spec/.history/{old.id}/ and the project "
                    "folder (src/, tests/) is the next survey's input"
                ),
            ),
        )
        self.on_notice(f"starting increment {new.id}")
        return new

    def _ensure_frozen(self) -> str:
        """Freeze the spec if nothing is frozen yet; if a frozen version
        already exists, compare it against the *current* concept/guidelines
        content and re-freeze — invalidating downstream outputs — only if
        they no longer match (T-330, concept §8/§16). An unchanged spec
        reuses the existing version (idempotent)."""
        sync_checks_yaml(self.folder)  # a hand-edited guidelines gate can change them (T-700)
        current_version = latest_version(self.folder)
        if current_version is None:
            return freeze_spec(self.folder, self.clock).version

        frozen = read_frozen(self.folder, current_version)
        concept_text = self.folder.read_text(self.folder.spec_concept_md) or ""
        guidelines_text = self.folder.read_text(self.folder.spec_guidelines_md) or ""
        project_state_text = self.folder.read_text(
            self.folder.spec_project_state_md, required=False
        )
        project_state_hash = (
            _sha256_text(project_state_text) if project_state_text is not None else None
        )
        requirements_text = self.folder.read_text(
            self.folder.spec_requirements_normalised_md, required=False
        )
        requirements_hash = (
            _sha256_text(requirements_text) if requirements_text is not None else None
        )
        checks_text = self.folder.read_text(self.folder.spec_checks_yaml, required=False)
        checks_hash = _sha256_text(checks_text) if checks_text is not None else None
        unchanged = (
            _sha256_text(concept_text) == frozen.concept_hash
            and _sha256_text(guidelines_text) == frozen.guidelines_hash
            and project_state_hash == frozen.project_state_hash
            and requirements_hash == frozen.requirements_hash
            and checks_hash == frozen.checks_hash
        )
        if unchanged:
            return current_version

        # invalidate before the freeze is committed: an interruption in between
        # leaves an incomplete freeze, and the next run does both again (PBH-43)
        return freeze_spec(
            self.folder,
            self.clock,
            before_commit=lambda new: self._invalidate_downstream_of_freeze(current_version, new),
        ).version

    def _invalidate_downstream_of_freeze(self, old_version: str, new_version: str) -> None:
        """Move tickets and `tickets.zip` aside into
        `spec/.invalidated/<new_version>/` — never delete — because they
        were built against a frozen spec that no longer matches what's on
        disk (T-330). Stage 2 will regenerate them against the new freeze;
        any Stage-3 progress recorded against `old_version` no longer
        counts as done (`resume_state(..., frozen_version=...)`, T-330)."""
        self._move_aside(new_version, self.folder.spec_tickets_dir, "tickets")
        self._move_aside(new_version, self.folder.root / "tickets.zip", "tickets.zip")
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict=f"concept/guidelines changed after spec was frozen as {old_version}",
                resolution=(
                    f"re-froze as {new_version}; prior tickets/implementation progress for "
                    f"{old_version} invalidated (moved aside, not deleted) and will be rebuilt"
                ),
                reasoning=(
                    "the frozen spec is the build's source of truth (concept §8); once it "
                    "drifts from what's on disk, everything built against the old version "
                    "must be treated as stale rather than silently reused (concept §16)"
                ),
            ),
        )

    def _move_aside(self, version: str, path: Path, name: str) -> None:
        self._move_into(self.folder.spec_invalidated_dir / version, path, name)

    def _move_into(self, directory: Path, path: Path, name: str) -> None:
        """Move `path` to `directory/name` — never delete (concept §16)."""
        if not path.exists():
            return
        destination = directory / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(destination))

    def invalidate_from(self, stage: str) -> None:
        """Force a full regeneration from `stage` onward, for `harness run
        --from <stage>` (T-330, concept §17): move `stage`'s artifact(s) —
        and everything they gate — aside into `spec/.invalidated/`, never
        deleting. The next `run()` regenerates them; re-freezing (and its
        own downstream invalidation) happens automatically once the concept/
        guidelines content actually changes."""
        # what an interrupted stage had written is looked at for edits first
        for unfinished in unfinished_stages(self.folder):
            self._set_aside_partial_output(unfinished)
        version = f"manual-{self.clock.now().strftime('%Y%m%dT%H%M%SZ')}"
        if stage == "requirements":
            self._move_aside(
                version,
                self.folder.spec_requirements_normalised_md,
                "requirements-normalised.md",
            )
            self._move_aside(
                version,
                self.folder.spec_requirements_normalised_json,
                "requirements-normalised.json",
            )
            self._move_aside(version, self.folder.spec_project_state_md, "project-state.md")
            self._move_aside(version, self.folder.spec_project_state_json, "project-state.json")
        if stage in ("requirements", "concept"):
            self._move_aside(version, self.folder.spec_interview_json, "interview.json")
            self._move_aside(version, self.folder.spec_concept_md, "concept.md")
            self._move_aside(version, self.folder.spec_open_questions_md, "open-questions.md")
            self._move_aside(version, self.folder.spec_phasing_yaml, "phasing.yaml")
            self._move_aside(version, self.folder.spec_guidelines_md, "guidelines.md")
            self._move_aside(version, self.folder.spec_tickets_dir, "tickets")
            self._move_aside(version, self.folder.root / "tickets.zip", "tickets.zip")
        elif stage == "guidelines":
            self._move_aside(version, self.folder.spec_guidelines_md, "guidelines.md")
            self._move_aside(version, self.folder.spec_tickets_dir, "tickets")
            self._move_aside(version, self.folder.root / "tickets.zip", "tickets.zip")
        elif stage == "tickets":
            self._move_aside(version, self.folder.spec_tickets_dir, "tickets")
            self._move_aside(version, self.folder.root / "tickets.zip", "tickets.zip")
        elif stage == "implement":
            set_aside_results(self.folder, self.folder.spec_invalidated_dir / version)

    def _should_stop_at_phase_boundary(self) -> bool:
        if self.config.implementation.phasing == "single":
            return False  # no phase boundary exists in single-phase mode (T-620)
        if self.config.gates.phase_boundary != "stop":
            return False
        if not later_phase_waits(self.folder):
            return False  # the last phase ends the build like a single one (PBH-60)
        phasing_text = self.folder.read_text(self.folder.spec_phasing_yaml, required=False)
        if not phasing_text:
            return False
        loaded: object = yaml.safe_load(phasing_text) or {}
        if not isinstance(loaded, dict):
            return False
        parsed = cast("dict[str, object]", loaded)
        return parsed.get("stop_after_active_phase") is True

    def _wrap_text_adapter(
        self, inner: TextStageAdapter, *, stage: str, route: ModelRoute
    ) -> TextStageAdapter:
        """Budget-track and run-log `inner`. The headroom check prices the
        route's real `max_tokens` (unset: the model's maximum). The survey
        and reviewer paths are agent calls with self-reported cost and stay
        outside this check (T-510, T-710)."""
        return _RecordingTextAdapter(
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
            path.relative_to(self.folder.root).as_posix(): _sha256_bytes_file(path)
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

    def _stage_is_approved(self, stage: str, path: Path) -> bool:
        """A stage is complete only when its artifact was generated *and*
        approved (T-320) — not merely present on disk. A crash between
        generation and gate approval, or an artifact edited after approval,
        both fall through to `False` and re-run the gate (or the stage)."""
        return approval_state(self.folder, stage, path) in ("approve", "edit")

    def _approval_request(
        self, stage: str, path: Path, text: str, edited: list[str], last_attempt: bool
    ) -> ApprovalRequest:
        last = latest_gate_outcome(self.folder, stage)
        rejected = (
            last
            if last is not None
            and last.decision == "reject"
            and last.feedback_used
            and last.increment in (None, active_increment(self.folder))
            else None
        )
        return ApprovalRequest(
            text=text,
            stage=stage,
            path=path,
            second_attempt=rejected is not None,
            feedback=rejected.feedback if rejected else None,
            rejected_text=rejected.rejected_text if rejected else None,
            replaced_edits=tuple(edited),
            last_attempt=last_attempt,
        )

    def _record_gate_outcome(
        self, stage: str, *, decision: str, artifact_text: str, feedback: str | None
    ) -> None:
        record_gate_outcome(
            self.folder,
            GateOutcome(
                timestamp=self.clock.now(),
                stage=stage,
                decision=decision,
                artifact_hash=hashlib.sha256(artifact_text.encode("utf-8")).hexdigest(),
                feedback=feedback,
                rejected_text=artifact_text if decision == "reject" else None,
            ),
        )

    def _apply_gate_to_file(
        self, stage: str, path: Path, policy: GatePolicy, *, last_attempt: bool = False
    ) -> None:
        text = self.folder.read_text(path) or ""
        edited = edited_before_rerun(self.folder, stage)
        if edited:
            # an edit of theirs was replaced: the user decides, also where the
            # gate would approve on its own (PBH-78)
            self.on_notice(
                f"before you approve the new {stage} result: {'; '.join(edited)}. It is not "
                "part of the new result"
            )
            policy = "interactive"
        phasing = self.config.implementation.phasing
        if stage == "concept" and phasing != "single" and (unsaid := phasing_notice(text)):
            self.on_notice(unsaid)
        try:
            approved = apply_gate(
                self._approval_request(stage, path, text, edited, last_attempt),
                policy=policy,
                io=self.gate_io,
            )
        except GateRejected as exc:
            self._record_gate_outcome(
                stage, decision="reject", artifact_text=text, feedback=str(exc)
            )
            raise

        if stage == "concept":
            check_phasing(self.folder, approved, phasing)
        if approved != text:
            self.folder.write_text(path, approved)
        if stage == "concept":
            sync_phasing(self.folder, phasing)
        decision = "approve" if approved == text else "edit"
        self._record_gate_outcome(stage, decision=decision, artifact_text=approved, feedback=None)

    def _ensure_stage_gated(
        self,
        stage: str,
        path: Path,
        policy: GatePolicy | Callable[[], GatePolicy],
        generate: Callable[[str | None], None],
        before_gate: Callable[[], None] = lambda: None,
    ) -> None:
        """Ensure `stage`'s artifact exists, generating it if not (T-320). If
        it is not yet approved against its *current* content — never gated,
        or edited by hand since the last approval — apply the gate directly
        to what is already on disk, without regenerating. Only a rejection
        triggers regeneration with its feedback, also one recorded by
        `harness gate` or by an earlier run (PBH-37), and only once: a second
        rejection in the same run propagates and halts it (bounded, no
        thrashing)."""
        feedback = self._rejection_feedback(stage)
        if stage in unfinished_stages(self.folder):
            # an interrupted regeneration keeps its feedback
            self._set_aside_partial_output(stage)
        elif feedback is not None and path.is_file():
            rejected = latest_gate_outcome(self.folder, stage)
            if rejected is not None and edited_since(self.folder, stage, path, rejected):
                feedback = None  # edited since: the user's version is gated
                self._keep_derived_edit(stage, rejected)
        if feedback is not None or not path.exists():
            self._generate_stage(stage, generate, feedback)
        before_gate()
        if self._stage_is_approved(stage, path):
            return
        # a callable policy is resolved *after* generation (the survey's
        # gate depends on what the survey found)
        resolve = policy if callable(policy) else (lambda: policy)
        try:
            self._apply_gate_to_file(stage, path, resolve())
        except GateRejected as exc:
            self._generate_stage(stage, generate, str(exc))
            before_gate()
            self._apply_gate_to_file(stage, path, resolve(), last_attempt=True)

    def _keep_derived_edit(self, stage: str, rejected: GateOutcome) -> None:
        """`checks.yaml` and `phasing.yaml` are written from the approved
        text, so an edit to them does not last: keep a copy and say so."""
        derived = {
            "guidelines": (self.folder.spec_checks_yaml, "guidelines.md"),
            "concept": (self.folder.spec_phasing_yaml, "concept.md"),
        }.get(stage)
        if derived is None or rejected.files is None:
            return
        path, source = derived
        name = path.relative_to(self.folder.root).as_posix()
        if stage_files(self.folder, stage).get(name) == rejected.files.get(name):
            return
        if not path.is_file():
            return
        version = f"edited-{self.clock.now().strftime('%Y%m%dT%H%M%S%fZ')}"
        target = self.folder.spec_invalidated_dir / version / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        self.on_notice(
            f"{name} is written from {source}, so your change to it does not last: make it "
            f"in {source}. A copy is in spec/.invalidated/{version}/"
        )

    def _settle_concept_change(self) -> None:
        """PBH-47: ask before the concept is changed. A rejection keeps the
        concept and has the guidelines adapted to it."""
        change = read_change(self.folder)
        if change is None:
            return
        concept = self.folder.read_text(self.folder.spec_concept_md) or ""
        if change.base != concept_hash(concept):
            drop_change(self.folder)  # proposed for a concept that has changed since
            return
        if change.rejected:
            if not change.adapted:  # an earlier rewrite was interrupted
                self._generate_stage("guidelines", self._generate_guidelines, None)
            return
        shown = approval_text(concept, change)
        phasing = self.config.implementation.phasing
        try:
            request = ApprovalRequest(
                text=shown,
                stage="concept",
                path=self.folder.spec_concept_md,
                change_reason=f"Conflict: {change.conflict}\nResolution: {change.resolution}",
                approved_before=concept,
            )
            approved = apply_gate(request, policy=self.config.gates.concept, io=self.gate_io)
            unchanged = approved == shown
            text = change.revised_concept if unchanged else without_header(approved)
            if text.strip() == concept.strip():
                raise GateRejected("the change was edited away")
            try:
                check_phasing(self.folder, text, phasing)
            except StageError as exc:
                if not unchanged:
                    raise
                raise GateRejected(f"the proposed concept cannot be used: {exc}") from exc
        except GateRejected as exc:
            self._keep_concept(change, str(exc))
            return
        self.folder.write_text(self.folder.spec_concept_md, text)
        sync_phasing(self.folder, phasing)
        self._record_gate_outcome("concept", decision="approve", artifact_text=text, feedback=None)
        drop_change(self.folder)
        if not unchanged:
            # the guidelines were checked against the proposal, not this text
            self._generate_stage("guidelines", self._generate_guidelines, None)
            # that check may propose again; only an edit leads here, so the
            # user ends it by approving or rejecting
            self._settle_concept_change()

    def _keep_concept(self, change: ConceptChange, reason: str) -> None:
        instruction = keep_concept_instruction(change, reason)
        # feedback on the guidelines that led here still applies
        earlier = latest_gate_outcome(self.folder, "guidelines")
        if earlier is not None and earlier.decision == "reject" and earlier.feedback:
            instruction += f"\nAlso still to address: {earlier.feedback}"
        write_change(
            self.folder,
            change.model_copy(update={"rejected": True, "instruction": instruction}),
        )
        self._generate_stage("guidelines", self._generate_guidelines, None)

    def _generate_stage(
        self, stage: str, generate: Callable[[str | None], None], feedback: str | None
    ) -> None:
        with stage_steps(self.folder, stage):
            if feedback is not None and stage == "tickets":
                self._set_aside_rejected_tickets()
            generate(feedback)
        # only now is the feedback used up: an interruption above keeps it
        if feedback is not None:
            rejected = latest_gate_outcome(self.folder, stage)
            if rejected is not None and rejected.decision == "reject":
                record_gate_outcome(
                    self.folder,
                    rejected.model_copy(
                        update={"timestamp": self.clock.now(), "feedback_used": True}
                    ),
                )

    def _set_aside_rejected_tickets(self) -> None:
        """Ticket files of a rejected attempt must not mix with the new ones."""
        version = f"rejected-{self.clock.now().strftime('%Y%m%dT%H%M%S%fZ')}"
        self._move_aside(version, self.folder.spec_tickets_dir, "tickets")
        self._move_aside(version, self.folder.root / "tickets.zip", "tickets.zip")
        self.on_notice(f"the rejected tickets are in spec/.invalidated/{version}/")

    def _rejection_feedback(self, stage: str) -> str | None:
        outcome = latest_gate_outcome(self.folder, stage)
        if outcome is None or outcome.decision != "reject" or outcome.feedback_used:
            return None
        if outcome.increment not in (None, active_increment(self.folder)):
            return None
        return outcome.feedback

    def _set_aside_partial_output(self, stage: str) -> None:
        """An interrupted stage (PBH-43) starts over; what it had written is
        moved to `spec/.invalidated/`, never deleted."""
        folder = self.folder
        outputs = {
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
            "tickets": [folder.spec_tickets_dir, folder.root / "tickets.zip"],
        }.get(stage, [])
        version = f"interrupted-{self.clock.now().strftime('%Y%m%dT%H%M%SZ')}"
        partial = [path for path in outputs if path.exists()]
        if not partial:
            return
        written = folder.written_hashes()
        named: list[str] = []
        edited = edited_before_rerun(folder, stage)
        for path in partial:
            for file in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if not file.is_file():
                    continue
                name = file.relative_to(folder.root).as_posix()
                if (
                    name == "tickets.zip"
                    or name not in written
                    and (file.name.startswith(".") or name.endswith("~"))
                    or written.get(name) == content_hash(file.read_bytes())
                ):
                    named.append(name)
                else:
                    moved = (Path(version) / file.relative_to(path.parent)).as_posix()
                    if name in written:
                        named.append(f"{name} (changed after the stage wrote it)")
                        edited.append(f"your version of {name} is in spec/.invalidated/{moved}")
                    else:  # an older harness, or a file it did not write
                        named.append(f"{name} (no record of the stage writing it)")
                        edited.append(f"what may be your {name} is in spec/.invalidated/{moved}")
        set_edited_before_rerun(folder, stage, edited)
        for path in partial:
            self._move_aside(version, path, path.name)
        self.on_notice(
            f"the {stage} stage did not finish last time and runs again; moved to "
            f"spec/.invalidated/{version}/: {', '.join(named)}"
        )

    def _survey_policy(self) -> GatePolicy:
        """The survey gate is skipped for a greenfield folder (T-610)."""
        if read_survey_mode(self.folder) == "greenfield":
            return "auto_approve"
        return self.config.gates.survey

    def _ensure_survey(self) -> None:
        self._ensure_stage_gated(
            "survey",
            self.folder.spec_project_state_md,
            self._survey_policy,
            self._generate_survey,
        )

    def rerun_survey(self) -> None:
        """`harness survey`: move the previous survey aside (never delete)
        and run Stage 0 again."""
        version = f"manual-{self.clock.now().strftime('%Y%m%dT%H%M%SZ')}"
        self._move_aside(version, self.folder.spec_project_state_md, "project-state.md")
        self._move_aside(version, self.folder.spec_project_state_json, "project-state.json")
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
        inspector = _LazyInspector(
            lambda: _RecordingInspector(
                self._resolve_inspector(),
                route.model,
                self.folder,
                self.clock,
                self.budget_guard,
                effort=route.effort,
            )
        )
        stage.run(self.folder, inspector, rendered_prompt="")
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
            concept_draft=(
                self.folder.resolve_project_path(self.config.project.concept_draft)
                if self.config.project.concept_draft is not None
                else None
            ),
        )
        stage.run(self.folder, adapter, rendered_prompt="")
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
            concept_draft=(
                self.folder.resolve_project_path(self.config.project.concept_draft)
                if self.config.project.concept_draft is not None
                else None
            ),
        )
        stage.run(self.folder, adapter, rendered_prompt="")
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
        stage.run(self.folder, adapter, rendered_prompt="")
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
        version = f"rebuild-{self.clock.now().strftime('%Y%m%dT%H%M%S%fZ')}"
        destination = self.folder.spec_invalidated_dir / version
        if set_aside_results(self.folder, destination, new_tickets=True):
            self.on_notice(
                "the tickets are written anew, so all of them are implemented again; "
                f"earlier results are in spec/.invalidated/{version}/"
            )
        stage.run(self.folder, adapter, rendered_prompt="")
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
        coding_adapter = _RecordingCodingAdapter(
            self.coding_adapter,
            self.config.models.implement.model,
            self.folder,
            self.clock,
            self.budget_guard,
            effort=self.config.models.implement.effort,
        )
        reviewer_adapter = _RecordingReviewerAdapter(
            self.reviewer_adapter,
            self.config.models.review.model,
            self.folder,
            self.clock,
            self.budget_guard,
            effort=self.config.models.review.effort,
        )
        proposals_inspector: InspectorAdapter | None = None
        if isinstance(self.reviewer_adapter, InspectorAdapter):
            proposals_inspector = _RecordingInspector(
                self.reviewer_adapter,
                self.config.models.review.model,
                self.folder,
                self.clock,
                self.budget_guard,
                stage="implement",
                template="review_proposals",
                effort=self.config.models.review.effort,
            )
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
            input_files=(
                (self.folder.resolve_project_path(self.config.project.concept_draft),)
                if self.config.project.concept_draft is not None
                else ()
            ),
            session_reserve_usd=self.config.budget.session_reserve_usd,
        )
        result = stage.run(self.folder, coding_adapter, rendered_prompt="")
        return result.blocking_questions
