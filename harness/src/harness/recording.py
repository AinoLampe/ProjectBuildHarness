"""Wrappers around the adapters that check the budget before a call to a model,
then run-log it and count what it cost (concept §14, T-310, T-510)."""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from harness.adapters.coding import AgentResult, CodingAgentAdapter, InspectorAdapter
from harness.adapters.text import (
    GenerationResult,
    TextStageAdapter,
    TokenUsage,
    compose_message,
)
from harness.budget import BudgetGuard, estimate_tokens_from_text
from harness.core.clock import Clock
from harness.core.errors import AgentCallFailed, AnswerTruncated, BudgetExceeded
from harness.folder import ProjectFolder
from harness.journal import RunLogEntry, append_run_log
from harness.sandbox import Sandbox
from harness.stages.review import ReviewerAdapter, ReviewerVerdictLike

_AGENT = "claude-code"


@dataclass(frozen=True)
class CallRecorder:
    """Records the calls one stage makes to one model: run-log entries and, for
    an agent, the budget check before and the accounting after."""

    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    stage: str
    model: str
    provider: str = _AGENT
    effort: str | None = None

    def log(
        self,
        template: str,
        *,
        version: str = "-",
        usage: TokenUsage,
        cost_usd: float,
        wall_time_s: float,
        event: str | None = None,
    ) -> None:
        append_run_log(
            self.folder,
            RunLogEntry(
                timestamp=self.clock.now(),
                stage=self.stage,
                provider_or_agent=self.provider,
                model=self.model,
                effort=self.effort,
                prompt_template=template,
                prompt_version=version,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                estimated_cost_usd=cost_usd,
                wall_time_s=wall_time_s,
                event=event,
            ),
        )

    def agent_call[R](
        self,
        call: Callable[[], R],
        *,
        template: str,
        source: str,
        measured: Callable[[R], tuple[TokenUsage, float]],
    ) -> R:
        """An agent call, which reports its own cost: `measured` reads the
        tokens and cost of its result, `source` names it to the budget."""
        self.guard.ensure_not_exceeded()
        start = time.perf_counter()
        try:
            result = call()
        except AgentCallFailed as failed:
            self.log(
                "failed_call",
                usage=TokenUsage(failed.input_tokens, failed.output_tokens),
                cost_usd=failed.cost_usd,
                wall_time_s=time.perf_counter() - start,
            )
            self.guard.record_direct_cost(f"{self.stage}.failed_call", failed.cost_usd)
            raise
        elapsed = time.perf_counter() - start
        usage, cost_usd = measured(result)
        self.log(template, usage=usage, cost_usd=cost_usd, wall_time_s=elapsed)
        self.guard.record_direct_cost(source, cost_usd)
        return result


def _of_agent_result(result: AgentResult) -> tuple[TokenUsage, float]:
    return result.usage, result.cost_usd


def _of_verdict(result: ReviewerVerdictLike) -> tuple[TokenUsage, float]:
    usage = getattr(result, "usage", None) or TokenUsage(0, 0)
    return usage, getattr(result, "cost_usd", 0.0)


def _no_op_warning(message: str) -> None:
    return None


@dataclass
class RecordingTextAdapter:
    """Wraps a `TextStageAdapter`: one `RunLogEntry` per `generate()`, plus a
    `"budget_warning"` event entry the first time cumulative spend crosses
    `warn_at_usd`."""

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
        recorder = CallRecorder(
            self.folder,
            self.clock,
            self.guard,
            self.stage,
            self.model,
            provider=self.provider,
            effort=self.effort,
        )

        def log(cost_usd: float) -> None:
            recorder.log(
                template_name,
                version=template_version,
                usage=usage,
                cost_usd=cost_usd,
                wall_time_s=elapsed,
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
            self.on_warning(
                f"budget warning: cumulative spend ${usage_result.total_spent_usd:.4f} "
                f"has crossed the warn threshold"
            )
            replace(recorder, effort=None).log(
                "-",
                usage=TokenUsage(0, 0),
                cost_usd=0.0,
                wall_time_s=0.0,
                event="budget_warning",
            )


@dataclass
class RecordingCodingAdapter:
    """Wraps a `CodingAgentAdapter` to record each `run()` call."""

    inner: CodingAgentAdapter
    model: str
    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    effort: str | None = None

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        recorder = CallRecorder(
            self.folder, self.clock, self.guard, "implement", self.model, effort=self.effort
        )
        return recorder.agent_call(
            lambda: self.inner.run(workdir, prompt, sandbox),
            template="implement_bootstrap",
            source="implement.run",
            measured=_of_agent_result,
        )


@dataclass
class RecordingReviewerAdapter:
    """Wraps a `ReviewerAdapter` to record each `review()` call."""

    inner: ReviewerAdapter
    model: str
    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    effort: str | None = None

    def with_root(
        self, root: Path, *, read_only: Sequence[Path] = ()
    ) -> "RecordingReviewerAdapter":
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
        recorder = CallRecorder(
            self.folder, self.clock, self.guard, "implement", self.model, effort=self.effort
        )
        return recorder.agent_call(
            lambda: self.inner.review(ticket, diff_paths, criteria, objective_results, prompt),
            template="review_gate",
            source=f"implement.review:{ticket}",
            measured=_of_verdict,
        )


@dataclass
class RecordingInspector:
    """Wraps an `InspectorAdapter` to record each `inspect()` call, by default
    under stage `survey` (T-610)."""

    inner: InspectorAdapter
    model: str
    folder: ProjectFolder
    clock: Clock
    guard: BudgetGuard
    stage: str = "survey"
    template: str = "survey_summarise"
    effort: str | None = None

    def inspect(self, prompt: str) -> AgentResult:
        recorder = CallRecorder(
            self.folder, self.clock, self.guard, self.stage, self.model, effort=self.effort
        )
        return recorder.agent_call(
            lambda: self.inner.inspect(prompt),
            template=self.template,
            source=self.stage,
            measured=_of_agent_result,
        )


class LazyInspector:
    def __init__(self, factory: Callable[[], InspectorAdapter]) -> None:
        self._factory = factory

    def inspect(self, prompt: str) -> AgentResult:
        return self._factory().inspect(prompt)
