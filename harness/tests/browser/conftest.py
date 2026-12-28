"""A real `harness ui` process and a real browser.

The browser tests are skipped when no browser can be started, unless
`HARNESS_TEST_BROWSER=1` requires them (CI). `HARNESS_TEST_CHROMIUM` names a
Chromium to use instead of the one Playwright installed.
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, sync_playwright


# per module, not per session: while Playwright runs it keeps an event loop
# going in this thread, and the async tests of other modules could not start
@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        try:
            started = playwright.chromium.launch(
                executable_path=os.environ.get("HARNESS_TEST_CHROMIUM") or None
            )
        except Exception as exc:
            if os.environ.get("HARNESS_TEST_BROWSER") == "1":
                raise
            pytest.skip(f"no browser: {str(exc).splitlines()[0]}")
        yield started
        started.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    context = browser.new_context()
    opened = context.new_page()
    errors: list[str] = []
    opened.on("pageerror", lambda error: errors.append(str(error)))
    yield opened
    context.close()
    assert not errors, "the page raised a script error"


@pytest.fixture
def serve(tmp_path: Path) -> Iterator[Callable[[Path], str]]:
    """Starts `harness ui` for a folder and returns the address it printed."""
    running: list[subprocess.Popen[str]] = []
    home = tmp_path / "home"

    def start(project: Path) -> str:
        # the user's own presets stay inside the test folder, on every system
        env = os.environ | {"HOME": str(home), "XDG_CONFIG_HOME": str(home), "APPDATA": str(home)}
        process = subprocess.Popen(
            [sys.executable, "-c", "from harness.cli import app; app()"]
            + ["ui", "--project", str(project), "--no-browser"],
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        running.append(process)
        assert process.stdout is not None
        line = process.stdout.readline()
        found = re.search(r"http://\S+", line)
        assert found, line
        return found.group()

    yield start
    for process in running:
        process.terminate()
        process.wait(timeout=30)
