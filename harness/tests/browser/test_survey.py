"""Proposed answers in the interview page (PBH-88)."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.sync_api import Page, Request, Route, expect

from harness.cli import interactive_ask_user
from harness.contracts import InterviewAnswers, InterviewRound, OpenQuestions, parse_structured
from tests.browser.test_run_page import serve_fake
from tests.fakes.fake_interview import SURVEY_JSON
from tests.unit.test_interview import drive
from tests.unit.test_worker import INTERACTIVE, project

__all__ = ["serve_fake"]
expect.set_options(timeout=30_000)


def open_survey(page: Page, tmp_path: Path, serve_fake: Callable[..., str]) -> None:
    page.goto(serve_fake(project(tmp_path, INTERACTIVE), "survey"))
    page.get_by_role("button", name="Start", exact=True).click()
    expect(page.get_by_role("heading", name="First interview, round 1")).to_be_visible()


def send(page: Page) -> InterviewAnswers:
    sent: list[str] = []

    def keep(request: Request) -> None:
        if request.url.endswith("/api/run/answers"):
            sent.append(request.post_data or "")

    page.on("request", keep)
    page.get_by_role("button", name="Send answers").click()
    expect(page.locator("#interview")).to_have_count(0)
    return InterviewAnswers.model_validate(json.loads(sent[0])["answers"])


def in_the_terminal(first: str, second: str) -> InterviewAnswers:
    asked = InterviewRound(**parse_structured(SURVEY_JSON, OpenQuestions).model_dump(), round=1)
    return drive(lambda: interactive_ask_user(asked), input_text=f"{first}\n{second}\n\n")


def test_nothing_is_preselected_and_open_questions_are_named(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    open_survey(page, tmp_path, serve_fake)
    question = page.locator('[data-item="Q-1"]')

    expect(question.locator("input:checked")).to_have_count(0)
    # the recommended one comes first and is labelled
    first = question.locator("label.option").first
    expect(first).to_contain_text("JWT")
    expect(first).to_contain_text("Recommended")
    expect(first).to_contain_text("No server state.")

    button = page.get_by_role("button", name="Send answers")
    button.click()
    expect(page.locator("#interview [role=alert]")).to_contain_text("Q-1, Q-2")
    expect(question.get_by_role("radio").first).to_be_focused()

    question.get_by_role("radio", name="Own answer").check()
    button.click()
    expect(page.locator("#interview [role=alert]")).to_contain_text("Q-1")
    expect(question.get_by_role("textbox", name="Own answer to Q-1")).to_be_focused()


@pytest.mark.parametrize(
    ("choice", "typed"), [("JWT", "1"), ("Session cookies", "2"), ("Decide later", "!defer")]
)
def test_a_choice_gives_the_same_answers_as_the_terminal(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str], choice: str, typed: str
) -> None:
    open_survey(page, tmp_path, serve_fake)
    page.locator('[data-item="Q-1"]').get_by_role("radio", name=choice).check()
    # a question without proposals keeps the text field
    plain = page.locator('[data-item="Q-2"]')
    expect(plain.get_by_role("radio")).to_have_count(0)
    plain.get_by_role("textbox", name="Answer to Q-2").fill("our team")

    assert send(page) == in_the_terminal(typed, "our team")


def test_an_own_answer_by_keyboard_survives_a_reload(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    open_survey(page, tmp_path, serve_fake)
    own = page.get_by_role("textbox", name="Own answer to Q-1")
    own.press_sequentially("OAuth")  # typing chooses "Own answer"
    later = page.locator('[data-item="Q-2"]').get_by_label("Decide later")
    later.press("Space")
    page.reload()

    expect(own).to_have_value("OAuth")
    expect(
        page.locator('[data-item="Q-1"]').get_by_role("radio", name="Own answer")
    ).to_be_checked()
    expect(later).to_be_checked()
    assert send(page) == in_the_terminal("OAuth", "!defer")

    page.get_by_text("Earlier interview rounds").click()
    earlier = page.locator("#earlier")
    expect(earlier).to_contain_text("OAuth")
    expect(earlier).to_contain_text("Proposed answers:")
    expect(earlier).to_contain_text("JWT Recommended")


def test_a_chosen_proposal_survives_a_reload(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    open_survey(page, tmp_path, serve_fake)
    radio = page.locator('[data-item="Q-1"]').get_by_role("radio", name="No login")
    radio.check()
    page.reload()

    expect(radio).to_be_checked()


@pytest.mark.parametrize(
    ("draft", "checked"),
    [('{"text": "typed", "defer": false}', "own"), ('{"defer": true}', "defer")],
)
def test_a_draft_of_the_earlier_version_is_taken_over(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str], draft: str, checked: str
) -> None:
    open_survey(page, tmp_path, serve_fake)
    page.get_by_role("textbox", name="Answer to Q-2").fill("x")  # creates the draft
    page.evaluate(
        """(draft) => {
          const key = Object.keys(localStorage).find((k) => k.startsWith("draft:"));
          localStorage.setItem(key, `{"Q-1": ${draft}}`);
        }""",
        draft,
    )
    page.reload()

    expect(page.locator(f'[data-item="Q-1"] input[value="{checked}"]')).to_be_checked()


def test_text_from_claude_is_shown_as_text(
    page: Page, tmp_path: Path, serve_fake: Callable[..., str]
) -> None:
    markup = "<img src=x onerror=window.ran=1>"

    def answer_with_markup(route: Route) -> None:
        response = route.fetch()
        data = cast("dict[str, Any]", response.json())
        if data.get("request"):
            option = data["request"]["round"]["blocking"][0]["options"][0]
            option["text"] = markup
            option["consequence"] = markup
        route.fulfill(response=response, json=data)

    page.route("**/api/run", answer_with_markup)
    open_survey(page, tmp_path, serve_fake)

    expect(page.locator('[data-item="Q-1"]')).to_contain_text(markup)
    expect(page.locator("#interview img")).to_have_count(0)
    assert page.evaluate("window.ran") is None
