"""What the browser tests do with the pages."""

from playwright.sync_api import Dialog, Locator, Page, expect


def accept(dialog: Dialog) -> None:
    dialog.accept()


def open_settings(page: Page) -> None:
    """The page starts on the run area."""
    page.get_by_role("button", name="Settings", exact=True).click()


def field(page: Page, path: str) -> Locator:
    return page.locator(f'[data-path="{path}"]')


def save(page: Page) -> None:
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#status")).to_have_text("No unsaved changes")


def group(page: Page, name: str) -> None:
    page.locator("#nav").get_by_role("button", name=name).click()


def apply_preset(page: Page, name: str, picker: str = "#preset") -> None:
    page.locator(picker).select_option(name)
    page.locator(f"{picker}-apply").click()
