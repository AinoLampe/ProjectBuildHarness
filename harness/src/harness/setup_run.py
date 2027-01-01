"""What a run needs before its first stage: the checks that it can work and the
orchestrator built from the config. `harness run`, `harness survey` and the
UI's worker share it."""

import os
from collections.abc import Callable, Mapping

from harness.adapters.anthropic_text import AnthropicTextAdapter
from harness.adapters.claude_cli import preflight_subscription, require_effort_support
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.adapters.text import TextStageAdapter
from harness.budget import RATE_TABLE, BudgetGuard, ModelRate
from harness.config import HarnessConfig, ModelRoute
from harness.contracts import InterviewAnswers, InterviewRound
from harness.core.clock import Clock, SystemClock
from harness.core.errors import AdapterError, HarnessError, PreflightFailed, SandboxSetupError
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest, GateIO, GateResponse
from harness.orchestrator import Orchestrator
from harness.sandbox import Sandbox
from harness.workspace import Workspace


def _merged_rate_table(config: HarnessConfig) -> dict[str, ModelRate]:
    """`budget.model_rates` overrides/extends `RATE_TABLE`'s defaults
    (T-370)."""
    merged = dict(RATE_TABLE)
    for model, rate in config.budget.model_rates.items():
        merged[model] = ModelRate(
            input_per_mtok_usd=rate.input_per_mtok_usd, output_per_mtok_usd=rate.output_per_mtok_usd
        )
    return merged


def _from_route(route: ModelRoute) -> AnthropicTextAdapter:
    return AnthropicTextAdapter.from_api_key(route.model, route.max_tokens, route.effort)


def _text_adapter(config: HarnessConfig, route: ModelRoute) -> TextStageAdapter:
    """The text adapter for one stage route under the configured backend: the
    Anthropic API (`api`) or the `claude` CLI on the subscription (PBH-3)."""
    if config.subscription_mode:
        return ClaudeCodeTextAdapter(route.model, route.max_tokens, effort=route.effort)
    return _from_route(route)


def _sandbox(folder: ProjectFolder, config: HarnessConfig, *, probe: bool = False) -> Sandbox:
    """The sandbox of the configured policy. A `probe` only asks the image's
    `claude` what it knows: offline, removed afterwards, as the host user."""
    return Sandbox(
        root=folder.root,
        network="offline" if probe else config.sandbox.network,
        container_image=config.sandbox.container_image,
        ephemeral=probe or config.sandbox.ephemeral,
        default_timeout_s=config.sandbox.command_timeout_s,
        agent_network=config.sandbox.agent_network,
        run_as_host_user=probe or config.sandbox.user == "host",
    )


def _claude_adapter(
    folder: ProjectFolder,
    config: HarnessConfig,
    sandbox: Sandbox,
    *,
    review_model: str,
    review_effort: str | None,
    implement_effort: str | None = None,
) -> ClaudeCodeAdapter:
    return ClaudeCodeAdapter(
        project_root=folder.root,
        implement_model=config.models.implement.model,
        review_model=review_model,
        command_timeout_s=config.implementation.agent_timeout_s,
        sandbox=sandbox,
        agent_in_container=config.sandbox.agent_in_container,
        agent_env_passthrough=config.agent_env_passthrough,
        subscription=config.subscription_mode,
        implement_effort=implement_effort,
        review_effort=review_effort,
    )


def preflight_backend(config: HarnessConfig, environ: Mapping[str, str] | None = None) -> None:
    """Fail early, before any stage runs, when the subscription backend cannot
    work: `claude` missing/too old/not logged in, or — for the in-container
    agent — the OAuth token the container needs is not set on the host (PBH-3).
    A no-op for the `api` backend."""
    if not config.subscription_mode:
        return
    env = os.environ if environ is None else environ
    try:
        preflight_subscription()
        if config.sandbox.agent_in_container:
            missing = [name for name in config.agent_env_passthrough if not env.get(name)]
            if missing:
                raise AdapterError(
                    f"agent_in_container needs {', '.join(missing)} in the environment — run "
                    "`claude setup-token` and export the token it prints"
                )
    except AdapterError as exc:
        raise PreflightFailed(str(exc), check="runtime.backend: claude_subscription") from exc


def preflight_effort(folder: ProjectFolder, config: HarnessConfig) -> None:
    """When an effort is configured, fail before the first paid call if the
    `claude` that would receive `--effort` does not know it (PBH-20)."""
    models = config.models
    agent_routes = [models.implement, models.review, models.survey]
    agent_effort = any(route is not None and route.effort for route in agent_routes)
    text_effort = any(route.effort for route in models.text_routes().values())
    try:
        # text stages use the host's `claude` on a subscription, the API otherwise
        host_agent = agent_effort and not config.sandbox.agent_in_container
        if host_agent or (text_effort and config.subscription_mode):
            require_effort_support()
        if agent_effort and config.sandbox.agent_in_container:
            sandbox = _sandbox(folder, config, probe=True)
            require_effort_support(
                command=sandbox.build_docker_command(["claude", "--help"], env=[])
            )
    except AdapterError as exc:
        raise PreflightFailed(str(exc)) from exc


def preflight_sandbox(folder: ProjectFolder, config: HarnessConfig) -> None:
    """Fail before the first paid call when Docker or the container image is
    not usable (PBH-40). Skipped when the configuration runs nothing in a
    container."""
    implementation = config.implementation
    if not (
        implementation.review.require_tests_green
        or implementation.epics.acceptance_tests
        or config.sandbox.agent_in_container
    ):
        return
    try:
        _sandbox(folder, config).preflight()
    except SandboxSetupError as exc:
        raise PreflightFailed(str(exc)) from exc


def preflight_parallel(folder: ProjectFolder, config: HarnessConfig) -> None:
    """For a run started in the UI: what parallel mode would refuse later,
    found before the first paid call (PBH-59). Raises `ProjectNotReady`."""
    if not config.implementation.parallel_active:
        return
    draft = config.project.concept_draft
    Workspace(
        folder.root,
        input_files=(folder.resolve_project_path(draft),) if draft is not None else (),
    ).check_ready()


def _nobody_to_approve(request: ApprovalRequest) -> GateResponse:
    raise HarnessError(f"no one is there to approve the {request.stage} stage")


def _nobody_to_ask(interview: InterviewRound) -> InterviewAnswers:
    raise HarnessError("no one is there to answer the interview")


def _discard(_message: str) -> None:
    return None


def build_orchestrator(
    folder: ProjectFolder,
    config: HarnessConfig,
    clock: Clock,
    *,
    gate_io: GateIO = _nobody_to_approve,
    ask_user: Callable[[InterviewRound], InterviewAnswers] = _nobody_to_ask,
    on_warning: Callable[[str], None] = _discard,
    on_notice: Callable[[str], None] = _discard,
) -> Orchestrator:
    """Build a real, single-provider (v0) orchestrator from config; the caller
    says how to reach the user."""
    concept_adapter = _text_adapter(config, config.models.concept)
    guidelines_adapter = _text_adapter(config, config.models.guidelines)
    tickets_adapter = _text_adapter(config, config.models.tickets)
    requirements_route = config.models.requirements
    requirements_adapter = _text_adapter(config, requirements_route) if requirements_route else None
    sandbox = _sandbox(folder, config)
    coding_adapter = _claude_adapter(
        folder,
        config,
        sandbox,
        review_model=config.models.review.model,
        review_effort=config.models.review.effort,
        implement_effort=config.models.implement.effort,
    )
    budget_guard = BudgetGuard(
        max_usd_per_run=config.budget.max_usd_per_run,
        warn_at_usd=config.budget.warn_at_usd,
        rate_table=_merged_rate_table(config),
        enforce=not config.subscription_mode,
    )
    survey_route = config.models.survey
    inspector_adapter = (
        _claude_adapter(
            folder,
            config,
            sandbox,
            review_model=survey_route.model,
            review_effort=survey_route.effort,
        )
        if survey_route is not None
        else coding_adapter
    )
    return Orchestrator(
        folder=folder,
        inspector_adapter=inspector_adapter,
        config=config,
        clock=clock,
        concept_adapter=concept_adapter,
        guidelines_adapter=guidelines_adapter,
        tickets_adapter=tickets_adapter,
        requirements_adapter=requirements_adapter,
        coding_adapter=coding_adapter,
        reviewer_adapter=coding_adapter,
        sandbox=sandbox,
        gate_io=gate_io,
        ask_user=ask_user,
        budget_guard=budget_guard,
        on_warning=on_warning,
        on_notice=on_notice,
    )


def check_and_build(
    folder: ProjectFolder,
    config: HarnessConfig,
    *,
    build: Callable[[ProjectFolder, HarnessConfig, Clock], Orchestrator] | None = None,
    parallel: bool = False,
) -> Orchestrator:
    """Every check before a run, then the orchestrator. `parallel` adds the
    check of the project's state for parallel mode."""
    preflight_backend(config)
    preflight_sandbox(folder, config)
    preflight_effort(folder, config)
    if parallel:
        preflight_parallel(folder, config)
    return (build or build_orchestrator)(folder, config, SystemClock())
