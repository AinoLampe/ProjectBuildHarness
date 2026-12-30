"""The Claude models the harness knows: names, API prices and the reasoning
effort levels they accept (PBH-19). The only place prices are written down;
`budget.RATE_TABLE` is derived from it and `budget.model_rates` overrides it.

Checked on 2026-12-28 against Anthropic's documentation:
https://platform.claude.com/docs/en/about-claude/pricing and
https://platform.claude.com/docs/en/build-with-claude/effort
Where a price depends on the prompt size, the higher one is listed, so the
budget check never estimates too low. Models with limited availability are not
listed; any other model ID can still be typed into the config.
"""

from dataclasses import dataclass
from typing import Literal, get_args

EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]
EFFORT_LEVELS: tuple[EffortLevel, ...] = get_args(EffortLevel)
_WITHOUT_XHIGH: tuple[EffortLevel, ...] = ("low", "medium", "high", "max")


@dataclass(frozen=True)
class CatalogModel:
    id: str
    name: str
    input_per_mtok_usd: float
    output_per_mtok_usd: float
    effort_levels: tuple[EffortLevel, ...] = EFFORT_LEVELS


MODELS: tuple[CatalogModel, ...] = (
    CatalogModel("claude-fable-5-2", "Claude Fable 5.2", 8.0, 40.0),
    CatalogModel("claude-opus-5-6", "Claude Opus 5.6", 4.0, 20.0),
    CatalogModel("claude-sonnet-5-6", "Claude Sonnet 5.6", 2.0, 10.0),
    # $0.10 / $0.50 up to 100,000 prompt tokens, the higher price above
    CatalogModel("claude-haiku-5-5", "Claude Haiku 5.5", 0.5, 2.5),
    CatalogModel("claude-fable-5-1", "Claude Fable 5.1", 10.0, 50.0),
    CatalogModel("claude-fable-5", "Claude Fable 5", 10.0, 50.0),
    CatalogModel("claude-opus-5-5", "Claude Opus 5.5", 4.0, 20.0),
    CatalogModel("claude-opus-5", "Claude Opus 5", 5.0, 25.0),
    CatalogModel("claude-opus-4-8", "Claude Opus 4.8", 5.0, 25.0),
    CatalogModel("claude-opus-4-7", "Claude Opus 4.7", 5.0, 25.0),
    CatalogModel("claude-opus-4-6", "Claude Opus 4.6", 5.0, 25.0, _WITHOUT_XHIGH),
    CatalogModel("claude-sonnet-5-5", "Claude Sonnet 5.5", 2.0, 10.0),
    CatalogModel("claude-sonnet-5", "Claude Sonnet 5", 2.0, 10.0),
    CatalogModel("claude-sonnet-4-6", "Claude Sonnet 4.6", 3.0, 15.0, _WITHOUT_XHIGH),
    CatalogModel("claude-haiku-4-5", "Claude Haiku 4.5", 1.0, 5.0, ()),
)

# Names that `claude` resolves to its current model of that family. They have no
# API price, and which effort levels they accept depends on the installed CLI.
CLAUDE_CODE_ALIASES: tuple[str, ...] = ("opus", "sonnet", "haiku")


def newest_model(family: str, models: tuple[CatalogModel, ...] = MODELS) -> CatalogModel | None:
    """The model of `family` (`opus`, `sonnet`, ...) with the highest version,
    wherever it stands in the list (PBH-90)."""
    found: list[tuple[tuple[int, ...], CatalogModel]] = []
    for model in models:
        _, name, *version = model.id.split("-")
        if name == family:
            found.append((tuple(int(part) for part in version), model))
    return max(found, key=lambda entry: entry[0])[1] if found else None


_BY_ID = {model.id: model for model in MODELS}


def find_model(model_id: str) -> CatalogModel | None:
    return _BY_ID.get(model_id)


def unsupported_effort(model_id: str, effort: str) -> bool:
    """True when the catalogue knows the model and that it rejects `effort`.
    Unknown models and aliases are not checked."""
    model = find_model(model_id)
    return model is not None and effort not in model.effort_levels
