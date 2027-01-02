"""What the settings page shows for each config field (PBH-23).

Types, allowed values, bounds and defaults are read from `HarnessConfig`; only
the words and the grouping are written here. Every field of the model has an
entry in `FIELDS` or a reason in `HIDDEN` (a test checks this). In a path,
`models.*` stands for every stage.
"""

from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from types import NoneType, UnionType
from typing import Literal, Union, cast, get_args, get_origin

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from harness.config import MAX_PARALLEL_SESSIONS_LIMIT, HarnessConfig
from harness.ui.stages import NAMES


@dataclass(frozen=True)
class Meta:
    label: str
    help: str
    group: str
    advanced: bool = False
    only_when_creating: bool = False


@dataclass(frozen=True)
class Stage:
    id: str
    label: str
    kind: Literal["text", "agent"]
    help: str
    # the stage whose settings apply while this one is not set
    fallback: str | None = None


GROUPS = {
    "requirements": "Requirements",
    "models": "Models",
    "budget": "Budget",
    "approvals": "Approvals",
    "implementation": "Implementation",
    "sandbox": "Sandbox",
    "project": "Project",
}

STAGES = (
    Stage(
        "requirements", NAMES["requirements"], "text", "Structures your requirements.", "concept"
    ),
    Stage("survey", NAMES["survey"], "agent", "Reads an existing project.", "review"),
    Stage("concept", NAMES["concept"], "text", "Writes the concept and asks you questions."),
    Stage("guidelines", NAMES["guidelines"], "text", "Writes the coding guidelines."),
    Stage("tickets", NAMES["tickets"], "text", "Splits the concept into tickets."),
    Stage("implement", NAMES["implement"], "agent", "Claude Code writes the code."),
    Stage("review", "Review", "agent", "Claude Code reviews the code."),
)

_G = "The harness stops after this step until you approve the result."

FIELDS: dict[str, Meta] = {
    "models.*.model": Meta("Model", "A model ID, or in subscription mode an alias.", "models"),
    "models.*.effort": Meta(
        "Effort", "Higher levels think longer and use more tokens. Unset: the default.", "models"
    ),
    "models.*.max_tokens": Meta(
        "Max output",
        "Longest answer in tokens. Only for text stages; empty: no limit but the model's own.",
        "models",
    ),
    "runtime.backend": Meta(
        "How Claude is reached",
        "`claude_subscription` uses your Claude login; `api` uses an API key from the environment.",
        "models",
    ),
    "budget.max_usd_per_run": Meta("Limit per run (USD)", "A run stops at this cost.", "budget"),
    "budget.warn_at_usd": Meta("Warn at (USD)", "A warning appears at this cost.", "budget"),
    "budget.model_rates": Meta(
        "Model prices",
        "USD per million tokens, for models the harness has no price for.",
        "budget",
        advanced=True,
    ),
    "budget.session_reserve_usd": Meta(
        "Reserve per parallel session (USD)",
        "Money set aside for each session running at the same time.",
        "budget",
        advanced=True,
    ),
    "gates.requirements": Meta("Requirements", _G, "approvals"),
    "gates.survey": Meta("Project survey", _G, "approvals"),
    "gates.concept": Meta("Concept", _G, "approvals"),
    "gates.guidelines": Meta("Guidelines", _G, "approvals"),
    "gates.tickets": Meta("Tickets", _G, "approvals"),
    "implementation.review.require_tests_green": Meta(
        "Tests must pass", "A ticket is only finished when its tests pass.", "implementation"
    ),
    "implementation.review.require_llm_review": Meta(
        "Claude reviews the code", "A second session reviews each ticket.", "implementation"
    ),
    "implementation.epics.acceptance_tests": Meta(
        "Acceptance tests per epic",
        "Write end-to-end tests for an epic first and require them at its end.",
        "implementation",
    ),
    "implementation.max_review_rounds": Meta(
        "Review rounds",
        "Attempts per ticket before the harness asks you for a decision.",
        "implementation",
    ),
    "implementation.blocking_severities": Meta(
        "Findings that block",
        "Review findings of these severities must be fixed.",
        "implementation",
        advanced=True,
    ),
    "implementation.phasing": Meta(
        "Scope",
        "`single`: build everything in the requirements now. "
        "`concept_decides`: the concept may move parts to later phases.",
        "implementation",
        advanced=True,
    ),
    "implementation.parallel_implementation_enabled": Meta(
        "Implement tickets in parallel",
        "Independent tickets are built at the same time, each in its own git worktree.",
        "implementation",
    ),
    "implementation.max_parallel_sessions": Meta(
        "Parallel sessions", "Most sessions at the same time.", "implementation"
    ),
    "implementation.parallel_link_paths": Meta(
        "Folders shared with parallel sessions",
        "Untracked folders in the project that each session needs, such as `.venv`.",
        "implementation",
        advanced=True,
    ),
    "implementation.agent_timeout_s": Meta(
        "Time limit per session (seconds)",
        "An implementer or reviewer session is stopped after this time.",
        "implementation",
        advanced=True,
    ),
    "sandbox.network": Meta(
        "Network for tests",
        "`offline`: no network. `full`: unrestricted access.",
        "sandbox",
    ),
    "sandbox.agent_network": Meta(
        "Network for the coding agent",
        "Only used when the agent runs in the container. It must reach its API.",
        "sandbox",
        advanced=True,
    ),
    "sandbox.agent_in_container": Meta(
        "Run the coding agent in the container",
        "The container image must contain the `claude` command.",
        "sandbox",
    ),
    "sandbox.container_image": Meta(
        "Container image", "The image tests and commands run in.", "sandbox"
    ),
    "sandbox.user": Meta(
        "User in the container",
        "`host`: your own user, so created files are yours. `image`: the image's user.",
        "sandbox",
        advanced=True,
    ),
    "sandbox.ephemeral": Meta(
        "Remove containers afterwards",
        "Each command gets a fresh container that is removed when it ends.",
        "sandbox",
        advanced=True,
    ),
    "sandbox.command_timeout_s": Meta(
        "Time limit per command (seconds)",
        "A test or build command is stopped after this time.",
        "sandbox",
        advanced=True,
    ),
    "sandbox.agent_env_passthrough": Meta(
        "Environment variables for the agent",
        "Names (never values) of variables handed to the agent in the container. "
        "Unset: the one the chosen login needs.",
        "sandbox",
        advanced=True,
    ),
    "project.name": Meta("Project name", "Required.", "project", only_when_creating=True),
    "project.mode": Meta(
        "New or existing project", "`auto` looks at the folder and decides.", "project"
    ),
    "project.concept_draft": Meta(
        "Your draft concept",
        "A file in the project whose concept is revised instead of writing a new one.",
        "project",
    ),
    "requirements.mode": Meta(
        "How requirements are structured",
        "`model`: Claude structures them. `passthrough`: one requirement per sentence or bullet.",
        "project",
    ),
    "brainstorm.max_rounds": Meta(
        "Question rounds",
        "Most rounds of questions about the concept; then it states assumptions.",
        "approvals",
    ),
    "prompts.template_dir": Meta(
        "Prompt template folder", "Your own prompt templates.", "project", advanced=True
    ),
    "prompts.version": Meta(
        "Prompt version", "Which version of the templates to use.", "project", advanced=True
    ),
}

_ONE_VALUE = "only one value is allowed"
_UNUSED = "the harness does not use it; the project folder is what you open"
HIDDEN: dict[str, str] = {
    "models.*.provider": "follows from how Claude is reached",
    "models.*.agent": _ONE_VALUE,
    "project.root": _UNUSED,
    "project.requirements": _UNUSED,
    "project.instructions": _UNUSED,
    "gates.phase_boundary": _ONE_VALUE,
    "brainstorm.on_exhaust": _ONE_VALUE,
    "implementation.order": _ONE_VALUE,
    "implementation.on_exhaust": _ONE_VALUE,
    "implementation.retry_budget": "deprecated; replaced by the review rounds",
    "sandbox.file_confinement": _ONE_VALUE,
    "sandbox.code_execution": _ONE_VALUE,
}

_BOUNDS = {"implementation.max_parallel_sessions": {"min": 1, "max": MAX_PARALLEL_SESSIONS_LIMIT}}


def _unwrap(annotation: object) -> object:
    """`X | None` -> `X`."""
    if get_origin(annotation) in (Union, UnionType):
        options = [a for a in get_args(annotation) if a is not NoneType]
        if len(options) == 1:
            return options[0]
    return annotation


def _submodel(annotation: object) -> type[BaseModel] | None:
    annotation = _unwrap(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def leaf_fields(
    model: type[BaseModel] = HarnessConfig, prefix: str = ""
) -> Iterator[tuple[str, FieldInfo]]:
    """Every setting of the config model, by dotted path."""
    for name, info in model.model_fields.items():
        nested = _submodel(info.annotation)
        if nested is None:
            yield f"{prefix}{name}", info
        elif prefix == "models.":
            continue
        elif name == "models":
            stage = _submodel(nested.model_fields["concept"].annotation)
            assert stage is not None
            yield from leaf_fields(stage, "models.*.")
        else:
            yield from leaf_fields(nested, f"{prefix}{name}.")


def _kind(annotation: object) -> tuple[str, list[str]]:
    annotation = _unwrap(annotation)
    origin = get_origin(annotation)
    if origin is Literal:
        return "enum", [str(a) for a in get_args(annotation)]
    if origin is list:
        item = get_args(annotation)[0]
        if get_origin(item) is Literal:
            return "multi", [str(a) for a in get_args(item)]
        return "list", []
    if origin is dict:
        return "rates", []
    for type_, kind in ((bool, "bool"), (int, "int"), (float, "float")):
        if annotation is type_:
            return kind, []
    return "text", []


def _default(path: str, info: FieldInfo) -> object:
    # the passthrough default depends on the backend, so none is shown
    if info.is_required() or path == "sandbox.agent_env_passthrough":
        return None
    value = info.get_default(call_default_factory=True)
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return cast("object", value)


def form_definition() -> dict[str, object]:
    fields: list[dict[str, object]] = []
    infos = dict(leaf_fields())
    for path, meta in FIELDS.items():
        info = infos[path]
        kind, choices = _kind(info.annotation)
        entry: dict[str, object] = {
            "path": path,
            **asdict(meta),
            "type": kind,
            "choices": choices,
            "default": _default(path, info),
            "required": info.is_required(),
        }
        for constraint in info.metadata:
            for attribute, key in (("ge", "min"), ("gt", "above"), ("le", "max")):
                if (bound := getattr(constraint, attribute, None)) is not None:
                    entry[key] = bound
        entry.update(_BOUNDS.get(path, {}))
        fields.append(entry)
    return {
        "groups": [{"id": key, "label": label} for key, label in GROUPS.items()],
        "stages": [asdict(stage) for stage in STAGES],
        "fields": fields,
    }
