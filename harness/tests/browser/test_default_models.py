"""Default models, "No preset" and the confirmation of Discard (PBH-89)."""

from collections.abc import Callable
from pathlib import Path

import pytest
from playwright.sync_api import Dialog, Page, expect

from harness.config import load_config
from tests.browser.test_settings_page import (
    CONFIG,
    apply_preset,
    field,
    group,
    open_settings,
    project,
    save,
    settings,
)

__all__ = ["project", "settings"]
MODEL = "models.{}.model"
NO_PRESET = "No preset (balanced defaults)"


@pytest.fixture
def new(page: Page, tmp_path: Path, serve: Callable[[Path], str]) -> Path:
    folder = tmp_path / "new"
    folder.mkdir()
    page.goto(serve(folder))
    open_settings(page)
    expect(field(page, MODEL.format("concept"))).to_have_value("claude-opus-5-6")
    return folder


def refuse(page: Page) -> list[str]:
    asked: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", dismiss)
    return asked


@pytest.mark.parametrize("backend", ["API key", "Claude subscription"])
def test_a_new_project_is_saved_without_a_preset(page: Page, new: Path, backend: str) -> None:
    expect(page.locator("#status")).to_have_text("No unsaved changes")
    assert not (new / "harness.config.yaml").exists()
    page.get_by_label(backend).check()
    field(page, "project.name").fill("fresh")
    save(page)

    models = load_config(new / "harness.config.yaml").models
    expected = "claude-opus-5-6" if backend == "API key" else "opus"
    assert models.concept.model == expected
    assert models.requirements is not None and models.survey is not None


def test_switching_exchanges_only_what_the_user_has_not_changed(page: Page, new: Path) -> None:
    field(page, MODEL.format("review")).fill("claude-fable-5-2")

    page.get_by_label("Claude subscription").check()
    expect(field(page, MODEL.format("concept"))).to_have_value("opus")
    expect(field(page, MODEL.format("guidelines"))).to_have_value("sonnet")
    expect(field(page, MODEL.format("review"))).to_have_value("claude-fable-5-2")

    page.get_by_label("API key").check()
    expect(field(page, MODEL.format("concept"))).to_have_value("claude-opus-5-6")
    expect(field(page, MODEL.format("review"))).to_have_value("claude-fable-5-2")


def test_a_stage_the_user_emptied_stays_empty(page: Page, new: Path) -> None:
    field(page, MODEL.format("survey")).fill("")
    page.get_by_label("Claude subscription").check()

    expect(field(page, MODEL.format("survey"))).to_have_value("")


def test_no_preset_brings_the_defaults_back_in_a_new_project(page: Page, new: Path) -> None:
    apply_preset(page, "API – low cost", "#setup-preset")
    expect(field(page, MODEL.format("concept"))).to_have_value("claude-sonnet-5-6")

    apply_preset(page, NO_PRESET, "#setup-preset")

    expect(field(page, MODEL.format("concept"))).to_have_value("claude-opus-5-6")
    group(page, "Budget")
    expect(field(page, "budget.max_usd_per_run")).to_have_value("10")
    assert not (new / "harness.config.yaml").exists()


def test_no_preset_after_a_preset_keeps_the_budget(settings: Page, project: Path) -> None:
    apply_preset(settings, "API – low cost")
    expect(field(settings, MODEL.format("guidelines"))).to_have_value("claude-haiku-5-5")
    settings.once("dialog", lambda dialog: dialog.accept())  # unsaved changes

    apply_preset(settings, NO_PRESET)

    expect(settings.locator("#banner")).to_contain_text("budget and other settings are unchanged")
    expect(field(settings, MODEL.format("guidelines"))).to_have_value("claude-sonnet-5-6")
    group(settings, "Budget")
    expect(field(settings, "budget.max_usd_per_run")).to_have_value("10")
    assert (project / "harness.config.yaml").read_text(encoding="utf-8") == CONFIG
    save(settings)
    config = load_config(project / "harness.config.yaml")
    assert config.models.survey is not None
    assert config.budget.max_usd_per_run == 10


def test_opening_an_existing_project_changes_nothing(settings: Page) -> None:
    expect(field(settings, MODEL.format("requirements"))).to_have_value("")
    expect(field(settings, MODEL.format("survey"))).to_have_value("")
    expect(settings.locator("#status")).to_have_text("No unsaved changes")


def test_discard_asks_and_cancelling_keeps_everything(settings: Page, project: Path) -> None:
    (project / "requirements.md").write_text("on disk", encoding="utf-8")
    settings.reload()
    open_settings(settings)
    field(settings, MODEL.format("concept")).fill("claude-opus-5-6")
    group(settings, "Requirements")
    text = settings.locator("#doc-requirements")
    text.fill("typed")
    discard = settings.get_by_role("button", name="Discard", exact=True)

    asked = refuse(settings)
    discard.click()
    assert "Discard 2 unsaved changes, including your text in requirements.md" in asked[0]
    expect(text).to_have_value("typed")
    expect(field(settings, MODEL.format("concept"))).to_have_value("claude-opus-5-6")

    settings.once("dialog", lambda dialog: dialog.accept())
    discard.click()
    expect(text).to_have_value("on disk")
    expect(field(settings, MODEL.format("concept"))).to_have_value("claude-opus-4-8")
    expect(settings.locator("#status")).to_have_text("No unsaved changes")
