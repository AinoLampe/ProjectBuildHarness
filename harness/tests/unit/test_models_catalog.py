"""The model catalogue (PBH-19)."""

from pathlib import Path

import pytest

from harness.budget import RATE_TABLE, ModelRate
from harness.config import validate_config
from harness.models_catalog import (
    CLAUDE_CODE_ALIASES,
    EFFORT_LEVELS,
    MODELS,
    CatalogModel,
    find_model,
    newest_model,
    unsupported_effort,
)


def test_ids_are_unique_prices_positive_and_levels_valid() -> None:
    assert len({model.id for model in MODELS}) == len(MODELS)
    for model in MODELS:
        assert model.name
        assert 0 < model.input_per_mtok_usd <= model.output_per_mtok_usd
        assert set(model.effort_levels) <= set(EFFORT_LEVELS)


def test_the_rate_table_is_the_catalogue() -> None:
    assert {
        m.id: ModelRate(m.input_per_mtok_usd, m.output_per_mtok_usd) for m in MODELS
    } == RATE_TABLE
    # models priced before the catalogue stay available
    assert {"claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5"} <= set(RATE_TABLE)


def test_aliases_are_listed_and_have_no_price() -> None:
    assert CLAUDE_CODE_ALIASES == ("opus", "sonnet", "haiku")
    assert not set(CLAUDE_CODE_ALIASES) & set(RATE_TABLE)


@pytest.mark.parametrize("model_id", [model.id for model in MODELS])
def test_every_model_is_accepted_for_text_stages_in_api_mode(tmp_path: Path, model_id: str) -> None:
    text = {"provider": "anthropic", "model": model_id}
    agent = {"agent": "claude-code", "model": model_id}
    config, issues = validate_config(
        {
            "project": {"name": "p", "root": ".", "requirements": "requirements.md"},
            "models": {
                "concept": text,
                "guidelines": text,
                "tickets": text,
                "implement": agent,
                "review": agent,
            },
        },
        tmp_path,
    )

    assert issues == []
    assert config is not None


@pytest.mark.parametrize(
    ("model_id", "effort", "unsupported"),
    [
        ("claude-opus-5-6", "max", False),
        ("claude-sonnet-4-6", "xhigh", True),
        ("claude-haiku-4-5", "low", True),
        ("opus", "max", False),
        ("some-future-model", "max", False),
    ],
)
def test_only_known_models_reject_an_effort(model_id: str, effort: str, unsupported: bool) -> None:
    assert unsupported_effort(model_id, effort) is unsupported


def test_find_model() -> None:
    model = find_model("claude-opus-5-6")
    assert model is not None and model.name == "Claude Opus 5.6"
    assert find_model("opus") is None


@pytest.mark.parametrize(
    ("family", "newest"),
    [
        ("fable", "claude-fable-5-2"),
        ("opus", "claude-opus-5-6"),
        ("sonnet", "claude-sonnet-5-6"),
        ("haiku", "claude-haiku-5-5"),
    ],
)
def test_the_newest_model_of_a_family(family: str, newest: str) -> None:
    model = newest_model(family)

    assert model is not None and model.id == newest
    assert newest_model(family, tuple(reversed(MODELS))) == model


def test_a_model_added_to_the_catalogue_is_found_wherever_it_stands() -> None:
    added = tuple(
        CatalogModel(model_id, model_id, 1, 1)
        for model_id in ("claude-opus-5-10", "claude-opus-6", "claude-haiku-5-5-20270101")
    )

    assert newest_model("opus", MODELS + added[:1]) == added[0]  # 5.10 is above 5.6
    assert newest_model("opus", MODELS + added) == added[1]
    assert newest_model("haiku", added + MODELS) == added[2]
    assert newest_model("unknown") is None
