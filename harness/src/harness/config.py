"""Pydantic v2 config model + YAML loader/validator for `harness.config.yaml`
(concept §4). v0 constrains text stages to the Anthropic provider and the
implement/review stages to the Claude Code agent; the `provider`/`agent` fields
exist for v1 pluggability but other values are rejected with a clear message.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import ErrorDetails

from harness.budget import RATE_TABLE
from harness.contracts import Severity
from harness.core.errors import ConfigError

GatePolicy = Literal["interactive", "auto_approve"]

_TEXT_STAGES = ("concept", "guidelines", "tickets")
_AGENT_STAGES = ("implement", "review")

# Sanity ceiling for `implementation.max_parallel_sessions`: more concurrent
# agent sessions than this only burns budget and rate limits.
MAX_PARALLEL_SESSIONS_LIMIT = 16


class _Strict(BaseModel):
    """Base model rejecting unknown fields, so a typo or stale key is a hard
    config error rather than a silently-ignored field."""

    model_config = ConfigDict(extra="forbid")


class ProjectConfig(_Strict):
    name: str
    root: Path
    requirements: Path
    instructions: Path | None = None
    # A user-supplied draft concept (R1): interviewed and revised by Stage 1a
    # instead of writing a concept from scratch (T-630).
    concept_draft: Path | None = None
    # `auto` detects greenfield vs existing (T-610); an explicit value overrides
    # detection and records a decision when it contradicts it.
    mode: Literal["auto", "greenfield", "existing"] = "auto"


class ModelRoute(_Strict):
    provider: str | None = None
    agent: str | None = None
    model: str
    # Text-stage generation ceiling (T-420); `None` uses the adapter's own
    # default. Not meaningful for agent stages (implement/review).
    max_tokens: int | None = None


class ModelsConfig(_Strict):
    concept: ModelRoute
    guidelines: ModelRoute
    tickets: ModelRoute
    implement: ModelRoute
    review: ModelRoute
    # Agent route for the Stage 0 project survey; `None` = use the review route.
    survey: ModelRoute | None = None
    # Text route for Stage 0a requirements normalisation (T-680); `None` =
    # use the concept route.
    requirements: ModelRoute | None = None

    @model_validator(mode="after")
    def _check_v0_provider_agent_constraints(self) -> "ModelsConfig":
        for stage_name in _TEXT_STAGES:
            route = getattr(self, stage_name)
            if route.provider != "anthropic":
                raise ValueError(
                    f"models.{stage_name}.provider must be 'anthropic' in v0, "
                    f"got {route.provider!r}"
                )
            if route.agent is not None:
                raise ValueError(f"models.{stage_name} must not set 'agent' (text stage)")
        for stage_name in _AGENT_STAGES:
            route = getattr(self, stage_name)
            if route.agent != "claude-code":
                raise ValueError(
                    f"models.{stage_name}.agent must be 'claude-code' in v0, got {route.agent!r}"
                )
            if route.provider is not None:
                raise ValueError(f"models.{stage_name} must not set 'provider' (agent stage)")
        if self.survey is not None:
            if self.survey.agent != "claude-code":
                raise ValueError(
                    f"models.survey.agent must be 'claude-code' in v0, got {self.survey.agent!r}"
                )
            if self.survey.provider is not None:
                raise ValueError("models.survey must not set 'provider' (agent stage)")
        if self.requirements is not None:
            if self.requirements.provider != "anthropic":
                raise ValueError(
                    "models.requirements.provider must be 'anthropic' in v0, "
                    f"got {self.requirements.provider!r}"
                )
            if self.requirements.agent is not None:
                raise ValueError("models.requirements must not set 'agent' (text stage)")
        return self


class GatesConfig(_Strict):
    # a rewrite can shift meaning, so the normalised requirements are shown
    # to the user by default (T-680)
    requirements: GatePolicy = "interactive"
    concept: GatePolicy = "interactive"
    guidelines: GatePolicy = "interactive"
    tickets: GatePolicy = "interactive"
    survey: GatePolicy = "interactive"
    phase_boundary: Literal["stop"] = "stop"


class RequirementsConfig(_Strict):
    # `model`: one structuring call; `passthrough`: no model call, one
    # requirement per sentence/bullet of the original (T-680).
    mode: Literal["model", "passthrough"] = "model"


class BrainstormConfig(_Strict):
    max_rounds: int = 3
    on_exhaust: Literal["proceed_with_documented_assumptions"] = (
        "proceed_with_documented_assumptions"
    )


class ReviewPolicy(_Strict):
    require_tests_green: bool = True
    require_llm_review: bool = True


class EpicsConfig(_Strict):
    # Write the epic's end-to-end acceptance tests first, into a pending
    # location, and activate them at the epic gate (T-670, concept §10.7).
    acceptance_tests: bool = True


class ImplementationConfig(_Strict):
    order: Literal["dependency_graph"] = "dependency_graph"
    review: ReviewPolicy = ReviewPolicy()
    epics: EpicsConfig = EpicsConfig()
    # Deprecated alias (T-660): `max_review_rounds = retry_budget + 1`.
    retry_budget: int | None = None
    # Implementer/reviewer rounds per unit before escalation (concept §10.3).
    max_review_rounds: int = 3
    # Findings of these severities block a `pass` (T-650).
    blocking_severities: list[Severity] = ["blocker", "major"]
    # `single` (default): everything in the requirements is in scope now and
    # the concept may not defer scope. `concept_decides` keeps the v0
    # phasing behaviour, dormant by default (T-620, concept §6.3).
    phasing: Literal["single", "concept_decides"] = "single"
    on_exhaust: Literal["escalate_to_user"] = "escalate_to_user"
    # Bounds a single `claude -p` implementer/reviewer invocation (T-380) so
    # a wedged agent process cannot block an unattended run forever.
    agent_timeout_s: float = 1800.0
    # Implement independent tickets concurrently, each in its own git worktree
    # (PBH-2). Off — or `max_parallel_sessions: 1` — keeps today's strictly
    # sequential behaviour.
    parallel_implementation_enabled: bool = False
    # Upper bound of concurrent implementation sessions.
    max_parallel_sessions: int = 2
    # Untracked project paths (dependency environments) that every parallel
    # session's worktree gets as a symlink to the project root's copy, so tests
    # that need them also run there. Entries that do not exist are skipped.
    parallel_link_paths: list[str] = Field(default_factory=lambda: [".venv", "node_modules"])

    @model_validator(mode="before")
    @classmethod
    def _reject_alias_and_replacement_together(cls, data: object) -> object:
        if isinstance(data, dict):
            keys = set(cast("dict[str, object]", data))
            if {"retry_budget", "max_review_rounds"} <= keys:
                raise ValueError(
                    "implementation.retry_budget (deprecated) and implementation."
                    "max_review_rounds are both set — remove retry_budget"
                )
        return cast("object", data)

    @model_validator(mode="after")
    def _check_parallel_sessions_range(self) -> "ImplementationConfig":
        if not 1 <= self.max_parallel_sessions <= MAX_PARALLEL_SESSIONS_LIMIT:
            raise ValueError(
                f"implementation.max_parallel_sessions must be between 1 and "
                f"{MAX_PARALLEL_SESSIONS_LIMIT}, got {self.max_parallel_sessions}"
            )
        return self

    @model_validator(mode="after")
    def _check_parallel_link_paths(self) -> "ImplementationConfig":
        for entry in self.parallel_link_paths:
            parts = Path(entry).parts
            if not entry or Path(entry).is_absolute() or ".." in parts or ".git" in parts:
                raise ValueError(
                    f"implementation.parallel_link_paths entries must be relative paths "
                    f"inside the project (no '..', no '.git'), got {entry!r}"
                )
        return self

    @property
    def parallel_active(self) -> bool:
        """True only when the switch is on and more than one session is allowed."""
        return self.parallel_implementation_enabled and self.max_parallel_sessions > 1

    @model_validator(mode="after")
    def _apply_deprecated_retry_budget(self) -> "ImplementationConfig":
        if self.retry_budget is not None:
            self.max_review_rounds = self.retry_budget + 1
        return self


class SandboxConfig(_Strict):
    file_confinement: Literal["project_root"] = "project_root"
    code_execution: Literal["container"] = "container"
    network: list[str] = []
    container_image: str = "harness/devcontainer:latest"
    # Fixed-in-v0: `file_confinement`/`code_execution` accept only the
    # literal values above; the two fields below are the tunable knobs.
    ephemeral: bool = True
    command_timeout_s: float = 1800.0
    # The coding agent's network policy (T-740): it must reach its API. Test
    # commands keep `network` (offline by default). Best-effort until a proxy
    # or DNS filter enforces the domain list (concept §20).
    agent_network: list[str] = ["api.anthropic.com"]
    # Run `claude -p` itself inside the container (opt-in until the image —
    # which must contain a `claude` binary — is validated).
    agent_in_container: bool = False
    # Host environment variables handed to the in-container agent by name.
    agent_env_passthrough: list[str] = ["ANTHROPIC_API_KEY"]


class ModelRateConfig(_Strict):
    """A project-supplied cost rate for one model (T-370), merged over
    `budget.RATE_TABLE`'s defaults so a project can price a model the
    harness doesn't ship a rate for, or override a stale default."""

    input_per_mtok_usd: float
    output_per_mtok_usd: float


class BudgetConfig(_Strict):
    max_usd_per_run: float = 25
    warn_at_usd: float = 15
    model_rates: dict[str, ModelRateConfig] = {}
    # Parallel implementation (PBH-7): the worst-case cost reserved for each
    # in-flight session before it starts, so N concurrent sessions together
    # cannot overshoot `max_usd_per_run`.
    session_reserve_usd: float = 2.0

    @model_validator(mode="after")
    def _check_session_reserve_positive(self) -> "BudgetConfig":
        if self.session_reserve_usd <= 0:
            raise ValueError(
                f"budget.session_reserve_usd must be greater than 0, got {self.session_reserve_usd}"
            )
        return self

    @model_validator(mode="after")
    def _check_warn_at_or_below_max(self) -> "BudgetConfig":
        if self.warn_at_usd > self.max_usd_per_run:
            raise ValueError(
                f"budget.warn_at_usd ({self.warn_at_usd}) must not exceed "
                f"budget.max_usd_per_run ({self.max_usd_per_run})"
            )
        return self


class PromptsConfig(_Strict):
    template_dir: Path = Path("./harness/prompts")
    version: str = "v1"


class HarnessConfig(_Strict):
    project: ProjectConfig
    models: ModelsConfig
    gates: GatesConfig = GatesConfig()
    requirements: RequirementsConfig = RequirementsConfig()
    brainstorm: BrainstormConfig = BrainstormConfig()
    implementation: ImplementationConfig = ImplementationConfig()
    sandbox: SandboxConfig = SandboxConfig()
    budget: BudgetConfig = BudgetConfig()
    prompts: PromptsConfig = PromptsConfig()

    @model_validator(mode="after")
    def _check_text_stage_models_have_budget_rates(self) -> "HarnessConfig":
        # only the text stages (concept/guidelines/tickets) route through
        # BudgetGuard today (T-370); Stage 3's agent/reviewer spend is
        # self-reported, not rate-table-estimated (DECISIONS.md T-220/T-510).
        known_models = set(RATE_TABLE) | set(self.budget.model_rates)
        routes = {name: getattr(self.models, name) for name in _TEXT_STAGES}
        if self.models.requirements is not None:
            routes["requirements"] = self.models.requirements
        for stage_name, route in routes.items():
            model = route.model
            if model not in known_models:
                raise ValueError(
                    f"models.{stage_name}.model {model!r} has no budget rate — add it to "
                    "budget.model_rates or use a model already in the default rate table"
                )
        return self


def _field_path(error: ErrorDetails) -> str:
    return ".".join(str(part) for part in error["loc"])


def load_config(path: Path, on_warning: Callable[[str], None] | None = None) -> HarnessConfig:
    """Load and validate `harness.config.yaml`, raising `ConfigError` naming
    the offending field on any failure."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"could not read config file {path}: {exc}") from exc

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc

    try:
        config = HarnessConfig.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = _field_path(first)
        raise ConfigError(f"{field}: {first['msg']}") from exc

    if config.implementation.retry_budget is not None and on_warning is not None:
        on_warning(
            "implementation.retry_budget is deprecated: use implementation.max_review_rounds "
            f"(treated as {config.implementation.retry_budget + 1} = retry_budget + 1)"
        )

    if not config.prompts.template_dir.is_absolute():
        # Resolved against the config file's own directory (T-400), not the
        # process CWD — so a relative `prompts.template_dir` behaves
        # identically regardless of where `harness run` is invoked from.
        config.prompts.template_dir = (path.parent / config.prompts.template_dir).resolve()

    return config
