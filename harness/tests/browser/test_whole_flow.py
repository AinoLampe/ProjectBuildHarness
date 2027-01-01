"""From an empty folder to a finished project, using only the page (PBH-36,
PBH-92)."""

import time
from collections.abc import Callable
from pathlib import Path

from playwright.sync_api import Locator, Page, expect

from tests.browser.test_run_page import accept, serve_fake
from tests.fakes.worker_project import INTERACTIVE, project

__all__ = ["serve_fake"]  # the fixture
expect.set_options(timeout=30_000)

# records what would be shown; shared by reloads, as the real permission is
NOTIFICATIONS = """
window.Notification = class {
  static permission = localStorage.getItem("permission") || "default";
  static async requestPermission() {
    localStorage.setItem("permission", "granted");
    window.Notification.permission = "granted";
  }
  constructor(title, options) {
    const told = JSON.parse(localStorage.getItem("test-told") || "[]");
    localStorage.setItem("test-told", JSON.stringify([...told, options.body]));
  }
};
"""


def told(page: Page) -> list[str]:
    return page.evaluate('JSON.parse(localStorage.getItem("test-told") || "[]")')


def heading(page: Page, name: str) -> Locator:
    return page.get_by_role("heading", name=name)


def button(page: Page, name: str) -> Locator:
    return page.get_by_role("button", name=name, exact=True)


def stop_and_resume(page: Page) -> None:
    button(page, "Stop").click()
    expect(page.locator('#ending[data-kind="stopped"]')).to_be_visible()
    button(page, "Resume").click()


def set_up(page: Page) -> None:
    """The first-time setup of the settings page."""
    button(page, "Set up the settings").click()
    page.locator('[data-path="project.name"]').fill("demo")
    # no preset: the balanced defaults are already there
    expect(page.locator("#setup-preset")).to_have_value("")
    page.locator("#setup-requirements").fill("build an authenticated project API")
    button(page, "Save").click()
    expect(page.locator("#status")).to_have_text("No unsaved changes")
    button(page, "Run").click()


def test_an_empty_folder_becomes_a_finished_project(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    page.add_init_script(NOTIFICATIONS)
    page.goto(serve_fake(root, "full"))
    page.on("dialog", accept)
    button(page, "Allow notifications").click()
    expect(page.locator("#notify")).to_be_hidden()

    set_up(page)
    button(page, "Start").click()

    expect(heading(page, "Approve: Normalised requirements")).to_be_visible()
    expect(page).to_have_title("(!) Project Build Harness")
    button(page, "Approve").click()

    # the interview, stopped and resumed
    expect(heading(page, "First interview, round 1")).to_be_visible()
    # read when the resumed run starts: Claude's answer after ours is unreadable
    (root.parent / "unusable-once").write_text("", encoding="utf-8")
    stop_and_resume(page)
    expect(heading(page, "First interview, round 1")).to_be_visible()
    # one proposed answer, one of our own
    page.locator('[data-item="Q-1"]').get_by_role("radio", name="JWT").check()
    page.get_by_role("textbox", name="Answer to Q-2").fill("our team")
    button(page, "Send answers").click()

    expect(page.locator('#ending[data-kind="unusable_answer"]')).to_be_visible()
    button(page, "Try again").click()

    # an approval, stopped and resumed; a reload tells nothing twice
    expect(heading(page, "Approve: Concept")).to_be_visible()
    expect(page.locator("#interview")).to_have_count(0)
    before = told(page)
    page.reload()
    expect(heading(page, "Approve: Concept")).to_be_visible()
    time.sleep(1.5)  # more than one round of polling
    assert told(page) == before
    # read when the resumed run starts, and used when it gets to implement
    (root.parent / "hang-implement").write_text("", encoding="utf-8")
    stop_and_resume(page)
    expect(heading(page, "Approve: Concept")).to_be_visible()
    button(page, "Approve").click()

    expect(heading(page, "Approve: Guidelines")).to_be_visible()
    button(page, "Approve").click()
    expect(heading(page, "Approve: Tickets")).to_be_visible()
    button(page, "Approve").click()

    # the implementation, stopped while the agent works
    expect(page.locator("#activity")).to_contain_text("Working on: implement")
    deadline = time.monotonic() + 60
    while not (root.parent / "sleeper.pid").is_file():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    stop_and_resume(page)

    expect(page.locator('#ending[data-kind^="finished"]')).to_be_visible()
    expect(page.locator("#ending")).to_contain_text("1 ticket(s) finished")
    expect(page).to_have_title("(done) Project Build Harness")
    messages = told(page)
    assert any("interview" in m for m in messages) and any("approval" in m for m in messages)
    assert messages[-1].startswith("The run has ended. Finished")


def test_a_usage_limit_and_a_reached_budget_say_what_to_do(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path, INTERACTIVE)
    page.goto(serve_fake(root, "usage"))
    button(page, "Start").click()
    card = page.locator('#ending[data-kind="usage_limit"]')
    expect(card).to_contain_text("Resume when the limit has reset")
    expect(card).to_contain_text("limit reached")
    expect(button(page, "Resume")).to_be_visible()


def test_a_reached_budget_links_to_its_setting(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    spent = INTERACTIVE.replace("max_usd_per_run: 1000", "max_usd_per_run: 0.000001").replace(
        "warn_at_usd: 900", "warn_at_usd: 0.000001"
    )
    root = project(tmp_path, spent)
    page.goto(serve_fake(root))
    button(page, "Start").click()
    expect(page.locator('#ending[data-kind="budget_reached"]')).to_be_visible()
    button(page, "Open the budget settings").click()
    expect(page.locator('[data-path="budget.max_usd_per_run"]')).to_be_visible()
