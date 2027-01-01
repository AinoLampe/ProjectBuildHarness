"""What a stopped run offers, and the run log, in a real browser (PBH-91)."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from playwright.sync_api import Dialog, Page, Route, expect

from harness.ui import endings
from tests.browser.test_run_page import accept, serve_fake
from tests.fakes.worker_project import INTERACTIVE, project

__all__ = ["serve_fake"]
expect.set_options(timeout=30_000)


def stop_on_an_unusable_answer(page: Page, tmp_path: Path, serve_fake: Callable[..., str]) -> Path:
    root = project(tmp_path, INTERACTIVE)
    (tmp_path / "unusable-once").write_text("", encoding="utf-8")
    page.goto(serve_fake(root, "unusable"))
    page.get_by_role("button", name="Start", exact=True).click()
    page.get_by_role("textbox", name="Answer to Q-1").fill("SQLite")
    page.get_by_role("button", name="Send answers").click()
    expect(page.locator('#ending[data-kind="unusable_answer"]')).to_be_visible()
    return root


def test_try_again_continues_without_asking_answered_rounds_again(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    stop_on_an_unusable_answer(page, tmp_path, serve_fake)
    ending = page.locator("#ending")
    # said without opening the technical details
    expect(ending.locator("p.explanation")).to_contain_text("nothing for you to correct")
    expect(ending.locator(".options li").first).to_contain_text("Recommended.")
    expect(ending.locator(".options code").first).to_contain_text("harness run --project")

    ending.get_by_role("button", name="Try again").click()

    expect(page.locator("#run-request button").first).to_be_visible()
    expect(page.locator("#interview")).to_have_count(0)


def test_rebuild_asks_for_confirmation_first(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    stop_on_an_unusable_answer(page, tmp_path, serve_fake)
    asked: list[str] = []

    def refuse(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", refuse)
    page.locator('#ending [data-action="rebuild"]').click()

    assert asked and asked[0].startswith("Rebuild from ")
    expect(page.locator('#ending[data-kind="unusable_answer"]')).to_be_visible()


def test_invalid_settings_open_the_group_with_the_error(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path, INTERACTIVE)
    messages = ["sandbox.network is not allowed"]

    def ended(route: Route) -> None:
        response = route.fetch()
        data = cast("dict[str, Any]", response.json())
        told = endings.describe(
            "invalid_config",
            project=root,
            stage=None,
            messages=messages,
            progress=data["progress"],
            missing=[],
            holder=None,
        )
        data["result"] = {"kind": "invalid_config", "messages": messages, "id": "x", **told}
        route.fulfill(response=response, json=data)

    page.route("**/api/run", ended)
    page.goto(serve_fake(root))
    page.get_by_role("button", name="Run", exact=True).click()
    page.get_by_role("button", name="Open the sandbox settings").click()

    expect(page.locator('[data-path="sandbox.network"]')).to_be_visible()
    expect(page.get_by_role("button", name="Sandbox", exact=True)).to_have_attribute(
        "aria-current", "page"
    )


def test_the_run_log_is_read_during_and_after_a_run(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    page.goto(serve_fake(project(tmp_path, INTERACTIVE)))
    page.get_by_text("Run log", exact=True).click()
    log = page.locator("#log")
    expect(log).to_contain_text("No runs recorded.")

    page.get_by_role("button", name="Start", exact=True).click()
    expect(page.locator("#interview")).to_be_visible()
    rows = log.locator("tbody tr")
    expect(rows.first).to_be_visible()  # while the run waits for an answer

    page.on("dialog", accept)
    page.get_by_role("button", name="Stop").click()
    page.locator('#ending [data-action="log"]').click()
    expect(log).to_have_attribute("open", "")
    stage = rows.first.locator("td").nth(1).inner_text()
    page.locator("#log-stage").select_option(stage)
    expect(rows.first).to_contain_text(stage)
