"""Balanced default models, taken from the built-in presets (PBH-89)."""

from pathlib import Path

import pytest

from harness.config import validate_config
from harness.presets import BACKENDS, PresetStore, balanced_models

STAGES = {"requirements", "survey", "concept", "guidelines", "tickets", "implement", "review"}


def test_every_builtin_preset_sets_all_seven_stages_and_is_valid(tmp_path: Path) -> None:
    presets, broken = PresetStore(tmp_path).list()

    assert not broken and len(presets) == 4
    for preset in presets:
        models = preset.config["models"]
        assert isinstance(models, dict)
        assert set(models) == STAGES, preset.name  # pyright: ignore[reportUnknownArgumentType]
        project = {"name": "p", "root": ".", "requirements": "requirements.md"}
        _, issues = validate_config({**preset.config, "project": project}, Path("."))
        assert not issues, (preset.name, issues)


@pytest.mark.parametrize(
    ("preset", "model"),
    [
        ("API – balanced", "claude-sonnet-5-6"),
        ("Subscription – balanced", "sonnet"),
        ("API – low cost", "claude-haiku-5-5"),
        ("Subscription – best quality", "opus"),
    ],
)
def test_the_models_of_requirements_and_survey(preset: str, model: str, tmp_path: Path) -> None:
    models = PresetStore(tmp_path).get(preset).config["models"]

    assert isinstance(models, dict)
    assert models["requirements"]["model"] == model
    assert models["survey"]["model"] == model


@pytest.mark.parametrize(
    ("backend", "preset"),
    [("api", "API – balanced"), ("x", "API – balanced")]
    + [("claude_subscription", "Subscription – balanced")],
)
def test_the_defaults_are_the_models_of_the_balanced_preset(
    backend: str, preset: str, tmp_path: Path
) -> None:
    defaults = balanced_models(backend)

    assert set(defaults.config) == {"models"}
    assert defaults.config["models"] == PresetStore(tmp_path).get(preset).config["models"]
    assert set(BACKENDS) == {"api", "claude_subscription"}
