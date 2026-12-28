"""The settings page in a real browser (PBH-24)."""

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from playwright.sync_api import Dialog, Locator, Page, expect

from harness.config import load_config

CONFIG = """\
project: { name: a, root: ., requirements: requirements.md }
# keep me
models:
  concept: { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets: { provider: anthropic, model: claude-opus-4-8 }
  implement: { agent: claude-code, model: claude-sonnet-4-6 }
  review: { agent: claude-code, model: claude-opus-4-8 }
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "harness.config.yaml").write_text(CONFIG, encoding="utf-8")
    return folder


@pytest.fixture
def settings(page: Page, project: Path, serve: Callable[[Path], str]) -> Page:
    page.goto(serve(project))
    expect(page.locator('[data-path="models.concept.model"]')).to_have_value("claude-opus-4-8")
    return page


def field(page: Page, path: str) -> Locator:
    return page.locator(f'[data-path="{path}"]')


def save(page: Page) -> None:
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#status")).to_have_text("No unsaved changes")


def group(page: Page, name: str) -> None:
    page.locator("#nav").get_by_role("button", name=name).click()


def test_change_model_and_effort_review_and_save(settings: Page, project: Path) -> None:
    field(settings, "models.concept.model").fill("claude-opus-5-6")
    field(settings, "models.concept.effort").select_option("high")
    field(settings, "models.survey.model").fill("claude-haiku-4-5")
    expect(settings.locator("#status")).to_contain_text("unsaved changes")
    assert field(settings, "models.survey.effort").is_enabled()

    settings.get_by_role("button", name="Review changes").click()
    expect(settings.locator("pre.diff")).to_contain_text("claude-opus-5-6")
    settings.get_by_role("button", name="Close").click()
    save(settings)

    config = load_config(project / "harness.config.yaml")
    assert config.models.concept.effort == "high"
    assert config.models.survey is not None and config.models.survey.agent == "claude-code"
    assert "# keep me" in (project / "harness.config.yaml").read_text(encoding="utf-8")


def test_an_emptied_optional_stage_falls_back_again(settings: Page, project: Path) -> None:
    field(settings, "models.requirements.model").fill("claude-haiku-4-5")
    save(settings)
    assert load_config(project / "harness.config.yaml").models.requirements is not None

    field(settings, "models.requirements.model").fill("")
    save(settings)

    assert load_config(project / "harness.config.yaml").models.requirements is None


def test_the_backend_can_be_switched_both_ways(settings: Page, project: Path) -> None:
    settings.get_by_role("radio", name="Claude subscription").check()
    save(settings)
    config = load_config(project / "harness.config.yaml")
    assert config.subscription_mode

    field(settings, "models.tickets.model").fill("opus")
    save(settings)
    settings.get_by_role("radio", name="API key").check()
    expect(settings.locator('[data-error="models.tickets.model"]')).to_contain_text("rate")
    expect(settings.get_by_role("button", name="Save", exact=True)).to_be_disabled()
    field(settings, "models.tickets.model").fill("claude-opus-5-6")
    expect(settings.locator('[data-error="models.tickets.model"]')).to_be_empty()
    save(settings)

    config = load_config(project / "harness.config.yaml")
    assert config.runtime.backend == "api" and config.models.concept.provider == "anthropic"


def test_an_unknown_model_asks_for_its_price(settings: Page, project: Path) -> None:
    expect(settings.locator('[data-rate-of="concept.input"]')).to_be_hidden()
    field(settings, "models.concept.model").fill("claude-new-9")
    expect(settings.locator('[data-error="models.concept.model"]')).to_contain_text("rate")
    settings.locator('[data-rate-of="concept.input"]').fill("1")
    settings.locator('[data-rate-of="concept.output"]').fill("2")
    save(settings)

    rates = load_config(project / "harness.config.yaml").budget.model_rates
    assert rates["claude-new-9"].output_per_mtok_usd == 2


def test_invalid_input_is_shown_at_the_field_and_blocks_saving(settings: Page) -> None:
    group(settings, "Budget")
    field(settings, "budget.max_usd_per_run").fill("-3")

    expect(settings.locator('[data-error="budget.max_usd_per_run"]')).not_to_be_empty()
    expect(settings.get_by_role("button", name="Save", exact=True)).to_be_disabled()
    expect(settings.locator('#nav [data-group="budget"]')).to_have_class(re.compile("has-error"))

    settings.locator('[data-reset="budget.max_usd_per_run"]').click()
    expect(settings.locator("#status")).to_have_text("No unsaved changes")


def test_every_kind_of_setting_can_be_changed(settings: Page, project: Path) -> None:
    group(settings, "Approvals")
    field(settings, "gates.concept").select_option("auto_approve")
    group(settings, "Implementation")
    field(settings, "implementation.epics.acceptance_tests").uncheck()
    field(settings, "implementation.max_review_rounds").fill("5")
    settings.get_by_text("Advanced").filter(visible=True).click()
    field(settings, "implementation.parallel_link_paths").fill(".venv\nvendor")
    settings.locator('input[value="minor"]').check()
    group(settings, "Sandbox")
    field(settings, "sandbox.network").select_option("full")
    group(settings, "Budget")
    settings.get_by_text("Advanced").filter(visible=True).click()
    settings.get_by_role("button", name="Add a model price").click()
    for label, text in [("Model ID", "m"), ("Input price", "3"), ("Output price", "4")]:
        settings.locator("#f-budget\\.model_rates").get_by_label(label).fill(text)
    save(settings)

    config = load_config(project / "harness.config.yaml")
    assert config.gates.concept == "auto_approve"
    assert not config.implementation.epics.acceptance_tests
    assert config.implementation.max_review_rounds == 5
    assert config.implementation.parallel_link_paths == [".venv", "vendor"]
    assert "minor" in config.implementation.blocking_severities
    assert config.sandbox.network == "full"
    assert config.budget.model_rates["m"].input_per_mtok_usd == 3


def test_an_address_list_for_the_network_can_be_replaced(
    page: Page, project: Path, serve: Callable[[Path], str]
) -> None:
    path = project / "harness.config.yaml"
    path.write_text(CONFIG + "sandbox:\n  network: [example.com]\n", encoding="utf-8")
    page.goto(serve(project))
    group(page, "Sandbox")
    expect(page.locator('[data-error="sandbox.network"]')).to_contain_text("no longer accepted")

    field(page, "sandbox.network").select_option("offline")
    save(page)

    assert load_config(path).sandbox.network == "offline"


def test_a_change_made_elsewhere_loses_neither_side(settings: Page, project: Path) -> None:
    path = project / "harness.config.yaml"
    path.write_text(CONFIG + "gates:\n  tickets: auto_approve\n", encoding="utf-8")
    field(settings, "models.concept.model").fill("claude-opus-5-6")

    settings.get_by_role("button", name="Save", exact=True).click()
    expect(settings.locator("#banner")).to_contain_text("changed elsewhere")
    settings.get_by_role("button", name="Reload the file and keep my entries").click()
    expect(field(settings, "gates.tickets")).to_have_value("auto_approve")
    expect(field(settings, "models.concept.model")).to_have_value("claude-opus-5-6")
    save(settings)

    config = load_config(path)
    assert config.gates.tickets == "auto_approve"
    assert config.models.concept.model == "claude-opus-5-6"


def test_broken_yaml_shows_the_line(
    page: Page, project: Path, serve: Callable[[Path], str]
) -> None:
    (project / "harness.config.yaml").write_text("models: [\n", encoding="utf-8")
    page.goto(serve(project))

    expect(page.locator("#banner")).to_contain_text("line 2")
    expect(page.get_by_role("button", name="Save", exact=True)).to_be_disabled()


def test_leaving_with_unsaved_changes_warns(settings: Page) -> None:
    field(settings, "models.concept.model").fill("claude-opus-5-6")
    asked: list[str] = []

    def answer(dialog: Dialog) -> None:
        asked.append(dialog.type)
        dialog.accept()

    settings.on("dialog", answer)
    settings.close(run_before_unload=True)
    settings.wait_for_event("close")

    assert asked == ["beforeunload"]
