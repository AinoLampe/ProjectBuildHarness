"""The model fields: a filtered list and names without a version (PBH-90)."""

from pathlib import Path

from playwright.sync_api import Page, expect

from harness.config import load_config
from tests.browser.test_settings_page import field, project, save, settings

__all__ = ["project", "settings"]


def options(page: Page) -> list[str]:
    return [
        o.get_attribute("data-value") or ""
        for o in page.get_by_role("listbox").get_by_role("option").all()
    ]


def test_typing_narrows_the_list_and_clearing_shows_all(settings: Page) -> None:
    model = settings.get_by_role("combobox", name="Guidelines: model")
    expect(settings.get_by_role("listbox")).to_have_count(0)
    model.click()  # the field has a value: all the same every model is shown
    everything = options(settings)
    assert {"claude-opus-5-6", "claude-sonnet-4-6", "claude-haiku-5-5"} <= set(everything)

    model.fill("hAi")

    assert options(settings) == ["claude-haiku-5-5", "claude-haiku-4-5"]
    model.fill("")
    assert options(settings) == everything
    model.fill("no such model")
    expect(settings.get_by_role("listbox")).to_have_count(0)
    expect(model).to_have_attribute("aria-expanded", "false")


def test_the_list_is_used_with_the_keyboard(settings: Page, project: Path) -> None:
    model = settings.get_by_role("combobox", name="Review: model")
    listbox = settings.get_by_role("listbox", name="Models for Review")
    model.press("ArrowDown")
    expect(listbox).to_be_visible()
    model.press("Escape")
    expect(listbox).to_be_hidden()
    expect(model).to_have_value("claude-opus-4-8")

    model.fill("haiku")
    model.press("ArrowDown")
    model.press("ArrowDown")
    model.press("ArrowUp")
    first = listbox.get_by_role("option").first
    expect(first).to_have_attribute("aria-selected", "true")
    expect(model).to_have_attribute("aria-activedescendant", "model-review-list-0")
    model.press("ArrowUp")  # round to the last one
    model.press("Enter")

    expect(listbox).to_be_hidden()
    expect(model).to_have_value("claude-haiku-4-5")
    save(settings)
    assert load_config(project / "harness.config.yaml").models.review.model == "claude-haiku-4-5"


def test_a_model_is_chosen_with_the_mouse(settings: Page) -> None:
    model = settings.get_by_role("combobox", name="Set all stages to")
    model.click()
    settings.get_by_role("option", name="claude-sonnet-5-6").click()

    expect(model).to_have_value("claude-sonnet-5-6")
    settings.locator("#all-apply").click()
    expect(field(settings, "models.concept.model")).to_have_value("claude-sonnet-5-6")


def test_a_short_name_with_an_api_key_offers_the_full_one(settings: Page, project: Path) -> None:
    model = field(settings, "models.concept.model")
    row = settings.locator("tr", has=model)
    model.fill("haiku")
    model.blur()
    expect(row.locator(".model-note")).to_contain_text("a full name is needed")
    expect(settings.get_by_role("button", name="Save", exact=True)).to_be_disabled()

    row.get_by_role("button", name="Use claude-haiku-5-5").click()

    expect(model).to_have_value("claude-haiku-5-5")
    expect(row.locator(".model-note")).to_be_empty()
    expect(row).to_contain_text("per million tokens")
    save(settings)


def test_a_short_name_with_the_subscription_is_explained(settings: Page, project: Path) -> None:
    settings.get_by_label("Claude subscription").check()
    model = field(settings, "models.concept.model")
    for stage in ("concept", "guidelines", "tickets", "implement", "review"):
        field(settings, f"models.{stage}.model").fill("haiku")
    model.blur()

    expect(settings.locator("tr", has=model).locator(".model-note")).to_have_text(
        "Claude Code uses its current model of the haiku family."
    )
    save(settings)
    assert load_config(project / "harness.config.yaml").models.concept.model == "haiku"


def test_an_unknown_name_is_noted(settings: Page) -> None:
    model = field(settings, "models.concept.model")
    model.fill("hai")

    expect(settings.locator("tr", has=model).locator(".model-note")).to_have_text(
        "The harness does not know this model."
    )
