"""Pydantic v2 config model + YAML loader/validator for `harness.config.yaml`
(concept §4). v0 constrains text stages to the Anthropic provider and the
implement/review stages to the Claude Code agent; the `provider`/`agent` fields
exist for v1 pluggability but other values are rejected with a clear message.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_core import ErrorDetails

from harness.adapters.claude_cli import API_CREDENTIAL_ENV_VARS
from harness.budget import RATE_TABLE
from harness.contracts import Severity
from harness.core.errors import ConfigError
from harness.folder import ProjectFolder
from harness.models_catalog import EffortLevel, find_model, unsupported_effort
from harness.sandbox import DEFAULT_IMAGE, NetworkAccess

GatePolicy = Literal["interactive", "auto_approve"]
# `api`: text stages call the Anthropic API (API key, USD-budgeted) — today's
# behaviour. `claude_subscription`: every stage runs through the `claude` CLI
# on the user's Claude subscription login (PBH-3).
Backend = Literal["api", "claude_subscription"]

# The provider value a text route carries per backend; in subscription mode the
# provider may also be omitted (it is derived from the backend).
_API_PROVIDER = "anthropic"
_SUBSCRIPTION_PROVIDER = "claude-code"

_TEXT_STAGES = ("concept", "guidelines", "tickets")
_AGENT_STAGES = ("implement", "review")

# Sanity ceiling for `implementation.max_parallel_sessions`: more concurrent
# agent sessions than this only burns budget and rate limits.
MAX_PARALLEL_SESSIONS_LIMIT = 16


class _Strict(BaseModel):
    """Base model rejecting unknown fields, so a typo or stale key is a hard
    config error rather than a silently-ignored field."""

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class ConfigIssue:
    """One thing wrong with a config: the dotted path of the field (empty when it
    is about the file as a whole) and why."""

    field: str
    message: str


class _FieldRules(ValueError):
    """Raised by a rule that compares values, so that each problem is still
    reported at its own field. Paths are relative to the model raising it."""

    def __init__(self, problems: list[tuple[str, str]]) -> None:
        super().__init__("; ".join(message for _, message in problems))
        self.problems = problems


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
    # Text-stage generation ceiling (T-420); `None` means no limit but the
    # model's own maximum (PBH-93). Not meaningful for agent stages.
    max_tokens: int | None = Field(default=None, ge=1)
    # Reasoning effort (PBH-20); `None` sends nothing, so the model's or the
    # CLI's own default applies. Higher levels use more output tokens.
    effort: EffortLevel | None = None

    @field_validator("model")
    @classmethod
    def _model_is_named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the model name must not be empty")
        return value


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
    def _check_agent_constraints(self) -> "ModelsConfig":
        # Provider checks for text stages depend on `runtime.backend`, so they
        # live in `HarnessConfig`; here only backend-independent shape rules.
        problems: list[tuple[str, str]] = []
        for stage_name, route in self.text_routes().items():
            if route.agent is not None:
                problems.append(
                    (
                        f"{stage_name}.agent",
                        f"models.{stage_name} must not set 'agent' (text stage)",
                    )
                )
        agent_routes = {name: getattr(self, name) for name in _AGENT_STAGES}
        if self.survey is not None:
            agent_routes["survey"] = self.survey
        for stage_name, route in agent_routes.items():
            if route.agent != "claude-code":
                problems.append(
                    (
                        f"{stage_name}.agent",
                        f"models.{stage_name}.agent must be 'claude-code' in v0, "
                        f"got {route.agent!r}",
                    )
                )
            if route.provider is not None:
                problems.append(
                    (
                        f"{stage_name}.provider",
                        f"models.{stage_name} must not set 'provider' (agent stage)",
                    )
                )
        if problems:
            raise _FieldRules(problems)
        return self

    def text_routes(self) -> dict[str, ModelRoute]:
        """The text-stage routes by stage name (requirements only when set)."""
        routes = {name: getattr(self, name) for name in _TEXT_STAGES}
        if self.requirements is not None:
            routes["requirements"] = self.requirements
        return routes

    def routes(self) -> dict[str, ModelRoute]:
        """Every configured route by stage name, text and agent stages."""
        routes = self.text_routes() | {name: getattr(self, name) for name in _AGENT_STAGES}
        if self.survey is not None:
            routes["survey"] = self.survey
        return routes


class RuntimeConfig(_Strict):
    """How the harness reaches the model (PBH-3). Per-stage model choice stays
    in `models.<stage>`; this only selects the transport and billing."""

    backend: Backend = "api"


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
    max_rounds: int = Field(default=3, ge=0)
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
    retry_budget: int | None = Field(default=None, ge=0)
    # Implementer/reviewer rounds per unit before escalation (concept §10.3).
    max_review_rounds: int = Field(default=3, ge=1)
    # Findings of these severities block a `pass` (T-650).
    blocking_severities: list[Severity] = ["blocker", "major"]
    # `single` (default): everything in the requirements is in scope now and
    # the concept may not defer scope. `concept_decides` keeps the v0
    # phasing behaviour, dormant by default (T-620, concept §6.3).
    phasing: Literal["single", "concept_decides"] = "single"
    on_exhaust: Literal["escalate_to_user"] = "escalate_to_user"
    # Bounds a single `claude -p` implementer/reviewer invocation (T-380) so
    # a wedged agent process cannot block an unattended run forever.
    agent_timeout_s: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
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
                raise _FieldRules(
                    [
                        (
                            "retry_budget",
                            "implementation.retry_budget (deprecated) and implementation."
                            "max_review_rounds are both set — remove retry_budget",
                        )
                    ]
                )
        return cast("object", data)

    @model_validator(mode="after")
    def _check_parallel_settings(self) -> "ImplementationConfig":
        problems: list[tuple[str, str]] = []
        if not 1 <= self.max_parallel_sessions <= MAX_PARALLEL_SESSIONS_LIMIT:
            problems.append(
                (
                    "max_parallel_sessions",
                    f"implementation.max_parallel_sessions must be between 1 and "
                    f"{MAX_PARALLEL_SESSIONS_LIMIT}, got {self.max_parallel_sessions}",
                )
            )
        for index, entry in enumerate(self.parallel_link_paths):
            parts = Path(entry).parts
            # `anchor`: on Windows `/abs` and `C:x` are not "absolute" but still leave the project
            if not entry or Path(entry).anchor or ".." in parts or ".git" in parts:
                problems.append(
                    (
                        f"parallel_link_paths.{index}",
                        f"implementation.parallel_link_paths entries must be relative paths "
                        f"inside the project (no '..', no '.git'), got {entry!r}",
                    )
                )
        if problems:
            raise _FieldRules(problems)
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
    # all or nothing; limiting addresses is a concept §20 open item (PBH-63)
    network: NetworkAccess = "offline"
    container_image: str = DEFAULT_IMAGE
    # Which user runs the commands in the container: "host" passes your own
    # uid/gid (Linux/macOS), so created files are yours; "image" keeps the
    # image's user (needed for rootless Docker).
    user: Literal["host", "image"] = "host"
    # Fixed-in-v0: `file_confinement`/`code_execution` accept only the
    # literal values above; the two fields below are the tunable knobs.
    ephemeral: bool = True
    command_timeout_s: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
    # The coding agent's network policy (T-740): it must reach its API. Test
    # commands keep `network` (offline by default).
    agent_network: NetworkAccess = "full"
    # Run `claude -p` itself inside the container (opt-in until the image —
    # which must contain a `claude` binary — is validated).
    agent_in_container: bool = False
    # Host environment variables handed to the in-container agent by name.
    # When not set explicitly, the default depends on the backend:
    # ANTHROPIC_API_KEY for `api`, CLAUDE_CODE_OAUTH_TOKEN for
    # `claude_subscription` (see `HarnessConfig.agent_env_passthrough`).
    agent_env_passthrough: list[str] = ["ANTHROPIC_API_KEY"]

    @field_validator("agent_env_passthrough")
    @classmethod
    def _names_only(cls, value: list[str]) -> list[str]:
        """`NAME=value` would put a secret into the file (and into presets)."""
        if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in value):
            raise ValueError(
                "only names of environment variables are allowed, never `NAME=value`; "
                "set the value in your environment"
            )
        return value

    @field_validator("network", "agent_network", mode="before")
    @classmethod
    def _no_address_lists(cls, value: object) -> object:
        """A list of addresses never limited anything; it must not silently
        become full access (PBH-63)."""
        if value == []:
            return "offline"
        if isinstance(value, list):
            raise ValueError(
                "a list of addresses is no longer accepted, because access could not be "
                "limited to them: any entry gave full access. Use `offline` or `full`."
            )
        return value


class ModelRateConfig(_Strict):
    """A project-supplied cost rate for one model (T-370), merged over
    `budget.RATE_TABLE`'s defaults so a project can price a model the
    harness doesn't ship a rate for, or override a stale default."""

    input_per_mtok_usd: float = Field(ge=0, allow_inf_nan=False)
    output_per_mtok_usd: float = Field(ge=0, allow_inf_nan=False)


class BudgetConfig(_Strict):
    max_usd_per_run: float = Field(default=25, ge=0, allow_inf_nan=False)
    warn_at_usd: float = Field(default=15, ge=0, allow_inf_nan=False)
    model_rates: dict[str, ModelRateConfig] = {}
    # Parallel implementation (PBH-7): the worst-case cost reserved for each
    # in-flight session before it starts, so N concurrent sessions together
    # cannot overshoot `max_usd_per_run`.
    session_reserve_usd: float = Field(default=2.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check_amounts(self) -> "BudgetConfig":
        problems: list[tuple[str, str]] = []
        if not self.session_reserve_usd > 0:
            problems.append(
                (
                    "session_reserve_usd",
                    "budget.session_reserve_usd must be greater than 0, "
                    f"got {self.session_reserve_usd}",
                )
            )
        if self.warn_at_usd > self.max_usd_per_run:
            problems.append(
                (
                    "warn_at_usd",
                    f"budget.warn_at_usd ({self.warn_at_usd}) must not exceed "
                    f"budget.max_usd_per_run ({self.max_usd_per_run})",
                )
            )
        if problems:
            raise _FieldRules(problems)
        return self


class PromptsConfig(_Strict):
    template_dir: Path = Path("./harness/prompts")
    version: str = "v1"


class HarnessConfig(_Strict):
    project: ProjectConfig
    models: ModelsConfig
    runtime: RuntimeConfig = RuntimeConfig()
    gates: GatesConfig = GatesConfig()
    requirements: RequirementsConfig = RequirementsConfig()
    brainstorm: BrainstormConfig = BrainstormConfig()
    implementation: ImplementationConfig = ImplementationConfig()
    sandbox: SandboxConfig = SandboxConfig()
    budget: BudgetConfig = BudgetConfig()
    prompts: PromptsConfig = PromptsConfig()

    @property
    def agent_env_passthrough(self) -> list[str]:
        """The env var names handed to the in-container agent (PBH-3)."""
        if self.subscription_mode and "agent_env_passthrough" not in self.sandbox.model_fields_set:
            return ["CLAUDE_CODE_OAUTH_TOKEN"]
        return list(self.sandbox.agent_env_passthrough)

    def concept_draft_path(self, folder: ProjectFolder) -> Path | None:
        """The configured concept draft inside the project, if there is one."""
        draft = self.project.concept_draft
        return folder.resolve_project_path(draft) if draft is not None else None

    @property
    def subscription_mode(self) -> bool:
        """True when every stage runs through the `claude` CLI on a subscription."""
        return self.runtime.backend == "claude_subscription"

    # Rules that compare sections. Pydantic only runs them once every field and
    # section on its own is valid, so their issues may appear only after the
    # field errors have been fixed.
    @model_validator(mode="after")
    def _check_across_sections(self) -> "HarnessConfig":
        problems = [
            *self._text_stage_provider_problems(),
            *self._missing_budget_rate_problems(),
            *self._unsupported_effort_problems(),
            *self._subscription_sandbox_problems(),
        ]
        if problems:
            raise _FieldRules(problems)
        return self

    def _text_stage_provider_problems(self) -> list[tuple[str, str]]:
        problems: list[tuple[str, str]] = []
        for stage_name, route in self.models.text_routes().items():
            where = f"models.{stage_name}.provider"
            if self.subscription_mode:
                if route.provider not in (None, _SUBSCRIPTION_PROVIDER):
                    problems.append(
                        (
                            where,
                            f"{where} {route.provider!r} does not fit runtime.backend "
                            "'claude_subscription' — omit it or use "
                            f"'{_SUBSCRIPTION_PROVIDER}'",
                        )
                    )
            elif route.provider != _API_PROVIDER:
                hint = (
                    " (use runtime.backend: claude_subscription to route text stages through "
                    "Claude Code)"
                    if route.provider == _SUBSCRIPTION_PROVIDER
                    else ""
                )
                problems.append(
                    (
                        where,
                        f"{where} must be '{_API_PROVIDER}' in v0 "
                        f"(runtime.backend 'api'), got {route.provider!r}{hint}",
                    )
                )
        return problems

    def _missing_budget_rate_problems(self) -> list[tuple[str, str]]:
        # Subscription mode is not billed per token: no USD rate is required
        # (PBH-3), and model aliases such as `opus` are fine.
        if self.subscription_mode:
            return []
        # only the text stages (concept/guidelines/tickets) route through
        # BudgetGuard today (T-370); Stage 3's agent/reviewer spend is
        # self-reported, not rate-table-estimated (DECISIONS.md T-220/T-510).
        known_models = set(RATE_TABLE) | set(self.budget.model_rates)
        return [
            (
                f"models.{stage_name}.model",
                f"models.{stage_name}.model {route.model!r} has no budget rate — add it to "
                "budget.model_rates or use a model already in the default rate table",
            )
            for stage_name, route in self.models.text_routes().items()
            if route.model not in known_models
        ]

    def _unsupported_effort_problems(self) -> list[tuple[str, str]]:
        problems: list[tuple[str, str]] = []
        for stage_name, route in self.models.routes().items():
            if route.effort is None or not unsupported_effort(route.model, route.effort):
                continue
            model = find_model(route.model)
            levels = ", ".join(model.effort_levels) if model and model.effort_levels else "none"
            problems.append(
                (
                    f"models.{stage_name}.effort",
                    f"models.{stage_name}.effort {route.effort!r} is not supported by "
                    f"{route.model!r} (supported: {levels})",
                )
            )
        return problems

    def _subscription_sandbox_problems(self) -> list[tuple[str, str]]:
        explicit = "agent_env_passthrough" in self.sandbox.model_fields_set
        if not (self.subscription_mode and self.sandbox.agent_in_container and explicit):
            return []
        forbidden = [n for n in self.sandbox.agent_env_passthrough if n in API_CREDENTIAL_ENV_VARS]
        if not forbidden:
            return []
        return [
            (
                "sandbox.agent_env_passthrough",
                f"sandbox.agent_env_passthrough must not contain {', '.join(forbidden)} with "
                "runtime.backend 'claude_subscription' — the API key would take precedence "
                "over the subscription login; pass CLAUDE_CODE_OAUTH_TOKEN instead",
            )
        ]


def _issues_of(error: ErrorDetails) -> list[ConfigIssue]:
    parts = [str(part) for part in error["loc"]]
    cause = error.get("ctx", {}).get("error")
    if isinstance(cause, _FieldRules):
        return [ConfigIssue(".".join([*parts, path]), message) for path, message in cause.problems]
    return [ConfigIssue(".".join(parts), error["msg"])]


def validate_config(
    data: object, config_dir: Path
) -> tuple[HarnessConfig | None, list[ConfigIssue]]:
    """Check parsed config data with the rules of `load_config`. Returns the
    config, or `None` and every issue found. `config_dir` is the folder of the
    config file, against which relative paths are resolved."""
    if data is None:
        return None, [
            ConfigIssue(
                "", "the file is empty; it must contain settings such as `project:` and `models:`"
            )
        ]
    if not isinstance(data, dict):
        return None, [ConfigIssue("", "must contain settings such as `project:` and `models:`")]
    try:
        config = HarnessConfig.model_validate(data)
    except ValidationError as exc:
        return None, [issue for error in exc.errors() for issue in _issues_of(error)]
    # Resolved against the config file's own directory (T-400), not the
    # process CWD — so a relative `prompts.template_dir` behaves identically
    # regardless of where `harness run` is invoked from.
    template_dir = config.prompts.template_dir
    try:
        resolved = (config_dir / template_dir).resolve()
    except (OSError, ValueError, RuntimeError) as exc:  # e.g. a null byte, a link loop
        return None, [ConfigIssue("prompts.template_dir", str(exc))]
    if not template_dir.is_absolute():
        config.prompts.template_dir = resolved
    return config, []


class _PlacedLoader(yaml.SafeLoader):
    """`SafeLoader` that says where a value it cannot build stands: for
    `2024-13-45` or `!!bool maybe` PyYAML raises a bare `ValueError` or
    `KeyError` without a line."""

    def construct_object(self, node: yaml.Node, deep: bool = False) -> object:
        try:
            return super().construct_object(node, deep)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        except yaml.YAMLError:
            raise
        except Exception as exc:
            raise yaml.constructor.ConstructorError(
                None, None, f"invalid value ({exc})", node.start_mark
            ) from exc


def _yaml_problem(error: Exception, text: str) -> str:
    """Where and why the YAML parser stopped, with lines counted from 1."""
    if isinstance(error, yaml.reader.ReaderError):
        line = text.count("\n", 0, error.position) + 1
        return f" at line {line}: {error.reason}"
    if isinstance(error, RecursionError):
        return ": it is nested too deeply"
    if not isinstance(error, yaml.MarkedYAMLError) or error.problem_mark is None:
        return f": {error}"
    mark = error.problem_mark
    where = f" at line {mark.line + 1}, column {mark.column + 1}: {error.problem}"
    # an unclosed quote or bracket is noticed far from where it opened
    start = error.context_mark
    if error.context and start is not None and start.line != mark.line:
        where += f" ({error.context} starting at line {start.line + 1})"
    return where


def parse_config_yaml(text: str, path: Path) -> object:
    """The data in `text`, or `ConfigError` saying where the YAML is broken."""
    try:
        return yaml.load(text, Loader=_PlacedLoader)  # a `SafeLoader`
    except (yaml.YAMLError, RecursionError) as exc:
        raise ConfigError(f"{path} is not valid YAML{_yaml_problem(exc, text)}") from exc


def load_config(path: Path, on_warning: Callable[[str], None] | None = None) -> HarnessConfig:
    """Load and validate `harness.config.yaml`, raising `ConfigError` naming
    the file, the offending fields and the reasons on any failure."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"could not read config file {path}: {exc}") from exc

    config, issues = validate_config(parse_config_yaml(raw_text, path), path.parent)
    if config is None:
        lines = [
            f"{path}: {issue.field}: {issue.message}" if issue.field else f"{path}: {issue.message}"
            for issue in issues
        ]
        raise ConfigError("\n".join(lines))

    if config.implementation.retry_budget is not None and on_warning is not None:
        on_warning(
            "implementation.retry_budget is deprecated: use implementation.max_review_rounds "
            f"(treated as {config.implementation.retry_budget + 1} = retry_budget + 1)"
        )
    return config
