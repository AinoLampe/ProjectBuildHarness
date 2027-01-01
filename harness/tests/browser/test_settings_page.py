"""The settings page in a real browser (PBH-24)."""

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import Dialog, Locator, Page, Route, expect

from harness.config import load_config
from harness.folder import ProjectFolder
from harness.journal import IncrementRecord, write_increment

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


def open_settings(page: Page) -> None:
    """The page starts on the run area."""
    page.get_by_role("button", name="Settings", exact=True).click()


@pytest.fixture
def settings(page: Page, project: Path, serve: Callable[[Path], str]) -> Page:
    page.goto(serve(project))
    open_settings(page)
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
    open_settings(page)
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
    open_settings(page)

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


def apply_preset(page: Page, name: str, picker: str = "#preset") -> None:
    page.locator(picker).select_option(name)
    page.locator(f"{picker}-apply").click()


def save_as_preset(page: Page, name: str) -> None:
    page.get_by_role("button", name="Save as preset").click()
    page.get_by_label("Name", exact=True).fill(name)
    page.get_by_label("Description").fill("mine")
    page.get_by_role("button", name="Save preset", exact=True).click()
    expect(page.locator("#banner")).to_contain_text("Preset saved.")


def test_applying_a_preset_only_fills_the_form(settings: Page, project: Path) -> None:
    apply_preset(settings, "Subscription – balanced")

    expect(field(settings, "models.concept.model")).to_have_value("opus")
    expect(settings.locator("#status")).to_contain_text("unsaved changes")
    assert (project / "harness.config.yaml").read_text(encoding="utf-8") == CONFIG
    save(settings)
    assert load_config(project / "harness.config.yaml").subscription_mode


def test_a_preset_asks_before_replacing_unsaved_changes(settings: Page) -> None:
    field(settings, "models.concept.model").fill("claude-opus-5-6")
    settings.once("dialog", lambda dialog: dialog.dismiss())

    apply_preset(settings, "Subscription – balanced")

    expect(field(settings, "models.concept.model")).to_have_value("claude-opus-5-6")


def test_an_own_preset_is_applied_in_another_project_and_deleted(
    settings: Page, page: Page, tmp_path: Path, serve: Callable[[Path], str]
) -> None:
    field(settings, "models.concept.model").fill("claude-opus-5-6")
    save_as_preset(settings, "Mine")
    settings.once("dialog", lambda dialog: dialog.accept())
    save_as_preset(settings, "Mine")  # asked before overwriting
    other = tmp_path / "other"
    other.mkdir()
    (other / "harness.config.yaml").write_text(CONFIG, encoding="utf-8")
    second = page.context.new_page()
    second.goto(serve(other))
    open_settings(second)

    apply_preset(second, "Mine")

    expect(field(second, "models.concept.model")).to_have_value("claude-opus-5-6")
    second.locator("#preset").select_option("Mine")
    second.once("dialog", lambda dialog: dialog.accept())
    second.get_by_role("button", name="Delete preset").click()
    expect(second.locator("#banner")).to_contain_text("Preset deleted.")
    expect(second.locator('#preset option[value="Mine"]')).to_have_count(0)


def test_a_broken_preset_file_is_named_and_blocks_nothing(
    page: Page, project: Path, tmp_path: Path, serve: Callable[[Path], str]
) -> None:
    address = serve(project)
    for folder in ("home", "home/Library/Application Support"):
        presets = tmp_path / folder / "harness" / "presets"
        presets.mkdir(parents=True)
        (presets / "bad.yaml").write_text("[", encoding="utf-8")
    page.goto(address)
    open_settings(page)

    expect(page.locator("#banner")).to_contain_text("bad.yaml")
    apply_preset(page, "Subscription – balanced")
    save(page)


def test_a_new_project_is_set_up_with_the_page(
    page: Page, tmp_path: Path, serve: Callable[[Path], str]
) -> None:
    folder = tmp_path / "new"
    folder.mkdir()
    page.goto(serve(folder))
    open_settings(page)

    field(page, "project.name").fill("fresh")
    apply_preset(page, "API – low cost", "#setup-preset")
    expect(field(page, "models.concept.model")).to_have_value("claude-sonnet-5-6")
    save(page)

    expect(page.locator("#setup")).to_have_count(0)
    config = load_config(folder / "harness.config.yaml")
    assert config.project.name == "fresh" and config.budget.max_usd_per_run == 10


def document(page: Page, name: str) -> Locator:
    return page.locator(f"#doc-{name}")


def start_increment(project: Path, text: str) -> None:
    """As a run leaves it: the increment holds the hash of the requirements."""
    folder = ProjectFolder(project)
    record = IncrementRecord(
        id="inc-0001",
        requirements_sha256=hashlib.sha256(text.encode()).hexdigest(),
        started_at=datetime.now(UTC),
    )
    write_increment(folder, record)


def test_both_texts_are_created_and_changed(settings: Page, project: Path) -> None:
    group(settings, "Requirements")
    # where the instructions are used, and where rules for the code belong (PBH-95)
    for said in (
        "only the structuring of the requirements and the concept interview",
        "guidelines approval",
        "CLAUDE.md in the project folder, which the reviewer does not load",
        "new increment",
    ):
        expect(settings.get_by_text(said).first).to_be_visible()
    document(settings, "requirements").fill("Grüße aus Köln.\n- ü\n")
    document(settings, "instructions").fill("Be brief.")
    expect(settings.locator("#status")).to_have_text("2 unsaved changes")
    settings.get_by_role("button", name="Review changes").click()
    expect(settings.locator("pre.diff").first).to_contain_text("Köln")
    settings.get_by_role("button", name="Close").click()
    save(settings)

    assert (project / "requirements.md").read_bytes() == "Grüße aus Köln.\n- ü\n".encode()
    assert (project / "instructions.md").read_text(encoding="utf-8") == "Be brief."
    assert (project / "harness.config.yaml").read_text(encoding="utf-8") == CONFIG


def test_a_new_increment_is_announced_before_saving(
    page: Page, project: Path, serve: Callable[[Path], str]
) -> None:
    (project / "requirements.md").write_bytes(b"one\r\ntwo\r\n")
    start_increment(project, "one\ntwo\n")
    page.goto(serve(project))
    open_settings(page)
    group(page, "Requirements")
    asked: list[str] = []

    def refuse(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()

    document(page, "requirements").fill("one\nthree\n")
    page.once("dialog", refuse)
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("button", name="Save", exact=True)).to_be_enabled()

    assert "new increment" in asked[0]
    assert (project / "requirements.md").read_bytes() == b"one\r\ntwo\r\n"
    page.once("dialog", lambda dialog: dialog.accept())
    save(page)
    assert (project / "requirements.md").read_bytes() == b"one\r\nthree\r\n"


def test_a_conflicting_text_keeps_both_sides(settings: Page, project: Path) -> None:
    group(settings, "Requirements")
    document(settings, "requirements").fill("mine")
    group(settings, "Budget")
    field(settings, "budget.max_usd_per_run").fill("30")
    (project / "requirements.md").write_text("theirs", encoding="utf-8")

    settings.get_by_role("button", name="Save", exact=True).click()

    expect(settings.locator("#banner")).to_contain_text("changed elsewhere")
    assert (project / "requirements.md").read_text(encoding="utf-8") == "theirs"
    assert (project / "harness.config.yaml").read_text(encoding="utf-8") == CONFIG
    expect(document(settings, "requirements")).to_have_value("mine")

    settings.get_by_role("button", name="Reload the file and keep my entries").click()
    group(settings, "Requirements")
    expect(settings.get_by_role("button", name="Save", exact=True)).to_be_disabled()
    expect(settings.locator('[data-theirs="requirements"]')).to_be_visible()
    settings.get_by_role("button", name="Use the file on disk").click()
    expect(document(settings, "requirements")).to_have_value("theirs")
    save(settings)
    assert (project / "requirements.md").read_text(encoding="utf-8") == "theirs"


def test_an_empty_folder_is_made_ready_for_a_run(
    page: Page, tmp_path: Path, serve: Callable[[Path], str]
) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    page.goto(serve(folder))
    open_settings(page)
    expect(page.locator('[data-empty="requirements"]').first).to_contain_text("empty")

    field(page, "project.name").fill("fresh")
    apply_preset(page, "Subscription – balanced", "#setup-preset")
    page.locator("#setup-requirements").fill("A calculator.")
    save(page)

    assert load_config(folder / "harness.config.yaml").project.name == "fresh"
    assert (folder / "requirements.md").read_text(encoding="utf-8") == "A calculator."


def test_preset_values_can_be_reset_in_a_new_project(
    page: Page, tmp_path: Path, serve: Callable[[Path], str]
) -> None:
    folder = tmp_path / "reset"
    folder.mkdir()
    page.goto(serve(folder))
    open_settings(page)
    field(page, "project.name").fill("n")
    apply_preset(page, "Subscription – best quality", "#setup-preset")
    expect(field(page, "models.concept.effort")).to_have_value("xhigh")

    field(page, "models.concept.effort").select_option("")
    field(page, "models.concept.max_tokens").fill("")

    expect(field(page, "models.concept.effort")).to_have_value("")
    expect(field(page, "models.concept.max_tokens")).to_have_value("")
    save(page)
    concept = load_config(folder / "harness.config.yaml").models.concept
    assert concept.effort is None and concept.max_tokens is None


def test_nothing_can_be_typed_while_saving(settings: Page, project: Path) -> None:
    held: list[Route] = []
    settings.route("**/api/save", lambda route: held.append(route))
    group(settings, "Requirements")
    document(settings, "requirements").fill("first")
    settings.get_by_role("button", name="Save", exact=True).click()
    settings.wait_for_timeout(300)

    assert settings.locator("main").evaluate("node => node.inert")
    assert settings.locator("footer").evaluate("node => node.inert")
    held[0].continue_()
    expect(settings.locator("#status")).to_have_text("No unsaved changes")
    assert not settings.locator("main").evaluate("node => node.inert")


def test_a_missing_price_is_reported_in_the_models_table(settings: Page) -> None:
    field(settings, "models.concept.model").fill("claude-new-9")
    settings.locator('[data-rate-of="concept.input"]').fill("1")

    error = settings.locator('[data-error="budget.model_rates.claude-new-9"]')
    expect(error).not_to_be_empty()


def test_an_increment_started_after_loading_is_announced(settings: Page, project: Path) -> None:
    group(settings, "Requirements")
    start_increment(project, "from a run")
    asked: list[str] = []

    def accept(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.accept()

    settings.once("dialog", accept)
    document(settings, "requirements").fill("new")
    save(settings)

    assert asked and "new increment" in asked[0]


def test_a_price_error_is_shown_where_it_is_typed_too(settings: Page) -> None:
    field(settings, "models.concept.model").fill("claude-new-9")
    group(settings, "Budget")
    settings.get_by_text("Advanced").filter(visible=True).click()
    settings.get_by_role("button", name="Add a model price").click()
    rates = settings.locator("#f-budget\\.model_rates")
    rates.get_by_label("Model ID").fill("claude-new-9")
    rates.get_by_label("Input price").fill("1")
    rates.get_by_label("Output price").fill("abc")

    expect(settings.locator('[data-error="budget.model_rates"]')).not_to_be_empty()
