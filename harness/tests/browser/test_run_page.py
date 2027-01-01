"""The run page in a real browser, with runs that use fake adapters (PBH-32)."""

import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Dialog, Page, Route, expect

from harness.folder import ProjectFolder
from harness.journal import current_escalations
from harness.outcome import EXIT_CODES
from harness.ui import endings
from tests.fakes.worker_project import INTERACTIVE, ROOT, project

expect.set_options(timeout=30_000)


@pytest.fixture
def serve_fake(tmp_path: Path) -> Iterator[Callable[..., str]]:
    """`harness ui` whose runs use the fake worker."""
    running: list[subprocess.Popen[str]] = []

    def start(root: Path, fake: str = "interview") -> str:
        home = str(tmp_path / "home")
        env = os.environ | {
            "HOME": home,
            "XDG_CONFIG_HOME": home,
            "APPDATA": home,
            "PYTHONPATH": str(ROOT),
            "FAKE_WORKER": fake,
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "tests.fakes.fake_ui", "ui", "--project", str(root)]
            + ["--no-browser"],
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=ROOT,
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


def accept(dialog: Dialog) -> None:
    dialog.accept()


def test_an_empty_folder_says_what_to_set_up(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    page.goto(serve_fake(empty))

    expect(page.get_by_text("Before a run can start:")).to_be_visible()
    expect(page.locator("#start")).to_have_count(0)
    page.get_by_role("button", name="Write the requirements").click()
    expect(page.locator("#doc-requirements")).to_be_visible()


def test_start_stop_and_resume_with_settings_locked_meanwhile(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path, INTERACTIVE)
    page.goto(serve_fake(root))
    page.on("dialog", accept)

    page.get_by_role("button", name="Start", exact=True).click()
    expect(page.locator("#activity")).to_contain_text("Waiting for your answers")
    expect(page.locator('#stages [data-stage="concept"]')).to_contain_text("waiting for you")
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#lock-note")).to_contain_text("read-only")
    assert page.locator("#main").evaluate("node => node.inert")

    page.reload()  # the run goes on
    page.get_by_role("button", name="Run", exact=True).click()
    expect(page.locator("#activity")).to_contain_text("Waiting for your answers")
    page.get_by_role("button", name="Stop").click()
    expect(page.locator("#ending")).to_contain_text("Stopped. Finished stages")
    expect(page.locator("#stop")).to_be_hidden()
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#lock-note")).to_be_hidden()
    assert not page.locator("#main").evaluate("node => node.inert")

    page.get_by_role("button", name="Run", exact=True).click()
    page.get_by_role("button", name="Resume").click()
    expect(page.locator("#activity")).to_contain_text("Waiting for your answers")


def test_a_server_that_is_gone_is_said_so(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path, INTERACTIVE)
    page.goto(serve_fake(root))
    expect(page.locator("#start")).to_be_visible()

    page.route("**/api/run", lambda route: route.abort())
    expect(page.locator("#connection")).to_contain_text("The server does not answer")


def test_the_interview_is_answered_in_the_page(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path, INTERACTIVE)
    address = serve_fake(root)
    page.goto(address)
    page.get_by_role("button", name="Start", exact=True).click()
    expect(page.get_by_role("heading", name="First interview, round 1")).to_be_visible()

    send = page.get_by_role("button", name="Send answers")
    send.press("Enter")  # the keyboard alone is enough
    expect(page.locator("#interview [role=alert]")).to_contain_text("Q-1")
    field = page.get_by_role("textbox", name="Answer to Q-1")
    expect(field).to_be_focused()
    page.keyboard.type("SQLite")
    page.reload()
    expect(field).to_have_value("SQLite")

    second = page.context.new_page()
    second.goto(address)
    expect(second.get_by_role("textbox", name="Answer to Q-1")).to_be_visible()
    second.route("**/api/run", lambda route: route.abort())  # it does not learn of the answer
    second.get_by_role("textbox", name="Answer to Q-1").fill("Postgres")

    send.click()
    expect(page.locator("#interview")).to_have_count(0)
    second.get_by_role("button", name="Send answers").click()
    second.unroute("**/api/run")
    expect(second.get_by_role("alert").filter(has_text="answered already")).to_be_visible()

    page.get_by_text("Earlier interview rounds").click()
    expect(page.locator("#earlier")).to_contain_text("SQLite")
    expect(page.locator("#earlier")).not_to_contain_text("Postgres")


def test_a_result_is_rejected_with_feedback_then_edited_and_approved(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path, INTERACTIVE)
    page.goto(serve_fake(root, "twice"))
    page.get_by_role("button", name="Start", exact=True).click()
    card = page.locator("#approval")
    expect(card.get_by_role("heading", name="Approve: Concept")).to_be_visible()

    card.get_by_role("button", name="Reject").click()
    expect(card).to_contain_text("The interview starts again")
    card.get_by_role("button", name="Send rejection").click()
    expect(card.locator(".error")).to_contain_text("needs feedback")
    card.get_by_role("textbox", name="What should be different?").fill("shorter")
    card.get_by_role("button", name="Send rejection").click()

    expect(card).to_contain_text("A new version after your rejection. Your feedback was: shorter")
    card.get_by_role("button", name="Edit").click()
    editor = card.get_by_role("textbox", name="Changed text")
    editor.fill(editor.input_value() + "\nAn added line. <script>window.ran = 1</script>\n")
    page.reload()
    card.get_by_role("button", name="Edit").click()
    expect(editor).to_have_value(re.compile("An added line."))
    card.get_by_role("button", name="Review changes").click()
    expect(card.locator("pre.diff")).to_contain_text("+An added line.")
    card.get_by_role("button", name="Approve this version").click()

    expect(page.locator("#ending")).to_be_visible()
    page.get_by_text("Approved results").click()
    page.locator('[data-result="concept"] summary').first.click()
    expect(page.locator('[data-result="concept"]')).to_contain_text("<script>window.ran = 1")
    assert page.evaluate("window.ran") is None


ENDINGS = {
    "finished": "Finished.",
    "finished_with_warnings": "Finished, with open points.",
    "escalation": "a decision of yours is needed",
    "phase_boundary": "The active phase is implemented.",
    "usage_limit": "usage limit",
    "budget_reached": "budget of this run is reached",
    "rejected_twice": "rejected a second time",
    "preflight_failed": "a check before the run failed",
    "container_unavailable": "Docker or the container image",
    "call_failed": "a call to Claude failed",
    "unusable_answer": "answer could not be used",
    "project_not_ready": "the project is not ready",
    "files_changed": "files of the harness were changed",
    "invalid_config": "the settings are not valid",
    "harness_error": "the run failed",
    "unexpected_error": "an unexpected error",
    "project_busy": "another run is working",
    "stopped": "Stopped. Finished stages",
}


def test_every_way_a_run_ends_has_its_own_words_and_next_step(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    assert set(ENDINGS) == set(EXIT_CODES)
    root = project(tmp_path, INTERACTIVE)
    ending = {"kind": "finished"}

    def answer(route: Route) -> None:
        response = route.fetch()
        data = response.json()
        messages = ["why <b>it</b> ended"]
        told = endings.describe(
            ending["kind"],
            project=root,
            stage="concept",
            messages=messages,
            progress=data["progress"],
            missing=[],
            holder=None,
        )
        data["result"] = {"kind": ending["kind"], "messages": messages, **told}
        route.fulfill(response=response, json=data)

    page.route("**/api/run", answer)
    page.goto(serve_fake(root))
    seen: set[str] = set()
    for kind, headline in ENDINGS.items():
        ending["kind"] = kind
        card = page.locator(f'#ending[data-kind="{kind}"]')
        expect(card.get_by_role("heading")).to_contain_text(headline)
        expect(card).to_contain_text("why <b>it</b> ended")
        seen.add(card.locator("p.explanation").inner_text())
        expect(card.locator(".options button").first).to_be_visible()
    assert len(seen) > 10  # the next steps differ
    page.unroute("**/api/run")


def test_a_question_of_a_stopped_run_is_answered_in_the_page(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path)
    page.goto(serve_fake(root, "escalate"))
    page.get_by_role("button", name="Start", exact=True).click()
    card = page.locator('[data-escalation="T-010"]')
    expect(card).to_be_visible()

    card.get_by_role("button", name="Choose this proposal").click()
    expect(card.get_by_role("alert")).to_contain_text("Choose a proposal first")
    card.get_by_role("textbox", name="Answer for T-010").fill("Use a queue")
    page.reload()
    expect(card.get_by_role("textbox", name="Answer for T-010")).to_have_value("Use a queue")
    card.get_by_role("button", name="Send answer").click()

    expect(card).to_have_count(0)
    page.get_by_role("button", name="Resume").click()
    expect(page.locator("#ending")).to_be_visible()


def test_the_questions_of_the_implementer_offer_answers_with_a_recommendation(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    root = project(tmp_path)
    page.goto(serve_fake(root, "ask"))
    page.get_by_role("button", name="Start", exact=True).click()
    card = page.locator('[data-escalation="T-010"]')
    # the recommended one comes first, and nothing is chosen for the user
    options = card.locator("label.option")
    expect(options.first).to_contain_text("Postgres Recommended")
    expect(card.locator("input:checked")).to_have_count(0)
    card.get_by_role("button", name="Send answers").click()
    expect(card.get_by_role("alert")).to_contain_text("Answer question 1 first")

    options.filter(has_text="SQLite").locator("input").check()
    card.get_by_role("button", name="Send answers").click()
    expect(card.get_by_role("alert")).to_contain_text("Answer question 2 first")
    card.get_by_role("textbox", name="Own answer to question 2 of T-010").fill("8080")
    page.reload()
    expect(options.filter(has_text="SQLite").locator("input")).to_be_checked()
    card.get_by_role("button", name="Send answers").click()

    expect(card).to_have_count(0)
    [record] = [e for e in current_escalations(ProjectFolder(root)) if e.resolution]
    assert record.resolution == (
        "Question: Which store?\nAnswer: SQLite — one file\nQuestion: Which port?\nAnswer: 8080"
    )


def test_a_document_being_read_stays_open_while_the_run_goes_on(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    config = INTERACTIVE.replace("guidelines: auto_approve", "guidelines: interactive")
    root = project(tmp_path, config)
    page.goto(serve_fake(root))
    page.on("dialog", accept)
    page.get_by_role("button", name="Start", exact=True).click()
    page.get_by_role("textbox", name="Answer to Q-1").fill("SQLite")
    page.get_by_role("button", name="Send answers").click()
    card = page.locator("#approval")
    card.get_by_role("button", name="Approve").click()
    expect(card.get_by_role("heading", name="Approve: Guidelines")).to_be_visible()

    page.get_by_text("Approved results").click()
    concept = page.locator('[data-result="concept"]')
    concept.locator("summary").first.click()
    expect(concept).to_have_attribute("open", "")
    card.get_by_role("button", name="Approve").click()  # the list grows

    expect(page.locator('[data-result="guidelines"]')).to_have_count(1)
    expect(concept).to_have_attribute("open", "")
