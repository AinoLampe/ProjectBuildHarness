"""Blocking interview questions carry proposed answers (PBH-87)."""

import json
from pathlib import Path

import pytest

import harness.cli as cli_module
from harness.cli import interactive_ask_user
from harness.contracts import (
    InterviewAnswers,
    InterviewRound,
    ItemDecision,
    OpenQuestions,
    QuestionItem,
    parse_structured,
    render_open_questions_md,
)
from harness.prompts import render_prompt
from harness.stages.concept import load_round
from tests.fakes.fake_interview import (
    ALL_READY_JSON,
    AUTH_OPTIONS,
    NO_BLOCKING_JSON,
    SURVEY_JSON,
    scripted_answers,
)
from tests.fakes.fake_text import FakeTextAdapter, gen
from tests.fakes.fake_ui import drive
from tests.fakes.projects import seeded_folder
from tests.fakes.scripts import READY_CONCEPT_WITH_PHASING
from tests.fakes.stages import make_concept_stage as make_stage


def survey_round() -> InterviewRound:
    return InterviewRound(**parse_structured(SURVEY_JSON, OpenQuestions).model_dump(), round=1)


def answer_of(answers: InterviewAnswers, item: str) -> tuple[str, str]:
    return next((d.decision, d.text) for d in answers.items if d.id == item)


# Q-1 is shown as: 1) JWT (recommended), 2) Session cookies, 3) No login
@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("1", ("answer", "JWT")),
        ("2", ("answer", "Session cookies")),
        ("OAuth with our SSO", ("answer", "OAuth with our SSO")),
        ("!defer", ("defer", "")),
        ("\n3", ("answer", "No login")),  # an empty reply chooses nothing
        ("7\n0\n2", ("answer", "Session cookies")),  # outside the list: asked again
    ],
)
def test_the_terminal_takes_a_number_or_an_own_answer(
    typed: str, expected: tuple[str, str]
) -> None:
    # then Q-2 and the assumption
    answers = drive(lambda: interactive_ask_user(survey_round()), input_text=f"{typed}\n5\n\n")

    assert answer_of(answers, "Q-1") == expected
    assert answer_of(answers, "Q-2") == ("answer", "5")  # no proposals: digits are text


def test_the_editor_answer_is_taken_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_edit(_initial: str) -> str:
        return "2\n"

    monkeypatch.setattr(cli_module, "edit_text", fake_edit)
    answers = drive(lambda: interactive_ask_user(survey_round()), input_text="!edit\nme\n\n")

    assert answer_of(answers, "Q-1") == ("answer", "2")


def test_the_terminal_lists_the_recommended_answer_first_and_marked(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def prompt(*_args: object, **_kwargs: object) -> str:
        return "1"

    monkeypatch.setattr(cli_module.typer, "prompt", prompt)
    interactive_ask_user(survey_round().model_copy(update={"assumptions": []}))

    shown = capsys.readouterr().out
    assert "  1) JWT (recommended)\n     No server state.\n  2) Session cookies\n" in shown


@pytest.mark.parametrize(
    "options",
    [
        AUTH_OPTIONS[:1],
        [*AUTH_OPTIONS, {"text": "d"}, {"text": "e"}],
        [{"text": "a", "recommended": True}, {"text": "b", "recommended": True}],
        [{"text": "a"}, {"text": "a"}],
        [{"text": "a"}, {"text": " "}],
        [{"text": "a"}, {"consequence": "no text"}],
        [{"text": "a"}, 5],
        "JWT or cookies",
        None,
    ],
)
def test_unusable_proposals_leave_a_free_text_question(options: object) -> None:
    answer = json.dumps({"blocking": [{"id": "Q-1", "text": "Auth?", "options": options}]})

    (question,) = parse_structured(answer, OpenQuestions).blocking

    assert question.options == []


def test_plain_sentences_are_proposals_and_none_need_be_recommended() -> None:
    (question,) = OpenQuestions.model_validate(
        {"blocking": [{"id": "Q-1", "text": "?", "options": ["a", "b"]}]}
    ).blocking

    assert [(o.text, o.recommended) for o in question.options] == [("a", False), ("b", False)]


def test_only_blocking_questions_keep_proposals() -> None:
    item = {"text": "x", "options": AUTH_OPTIONS}
    questions = OpenQuestions.model_validate(
        {"assumptions": [{"id": "A-1", **item}], "suggestions": [{"id": "S-1", **item}]}
    )

    assert questions.assumptions[0].options == []
    assert questions.suggestions[0].options == []


def test_the_chosen_text_and_the_proposals_reach_the_next_prompt(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    adapter = FakeTextAdapter(
        script=[
            gen(SURVEY_JSON),
            gen(NO_BLOCKING_JSON),
            gen(READY_CONCEPT_WITH_PHASING),
            gen(NO_BLOCKING_JSON),
            gen(ALL_READY_JSON),
        ]
    )
    answered = [
        ItemDecision(id="Q-1", decision="answer", text="JWT"),
        ItemDecision(id="Q-2", decision="defer"),
    ]

    make_stage(folder, scripted_answers(answered)).run(folder, adapter, "")

    second = adapter.calls[1][0]
    assert "- Q-1: JWT" in second
    assert "Proposed answer (recommended): JWT: No server state." in second
    assert "Q: Auth: cookies or JWT?\nA: JWT" in adapter.calls[2][0]


def test_the_document_lists_the_proposals() -> None:
    text = render_open_questions_md(survey_round())

    assert "- [Q-1] [high] Auth: cookies or JWT?\n  - Proposed answer (recommended): JWT" in text
    assert "  - Proposed answer: Session cookies: The server keeps state." in text


def test_a_round_saved_before_the_proposals_is_still_read() -> None:
    saved = json.dumps(
        {
            "asked": {"blocking": [{"id": "Q-1", "text": "?", "severity": "med"}], "round": 1},
            "answers": {"items": [{"id": "Q-1", "decision": "answer", "text": "x"}]},
        }
    )

    interview, answers = load_round(saved)

    assert interview.blocking[0].options == []
    assert answers.items[0].text == "x"


@pytest.mark.parametrize("name", ["brainstorm", "concept_self_review"])
def test_the_prompts_ask_for_proposed_answers(name: str) -> None:
    variables: dict[str, str] = dict.fromkeys(
        (
            "requirements",
            "flagged_ambiguities",
            "instructions",
            "qa_transcript",
            "project_state",
            "draft_concept",
            "concept",
        ),
        "",
    )

    prompt = render_prompt(name, "v1", variables)

    assert "2 to 4 proposed answers" in prompt
    assert '"recommended": true' in prompt


def test_a_null_in_an_optional_field_keeps_the_proposals() -> None:
    item = QuestionItem.model_validate(
        {
            "id": "Q-1",
            "text": "Which?",
            "options": [{"text": "a", "consequence": None}, {"text": "b", "recommended": None}],
        }
    )

    assert [option.text for option in item.options] == ["a", "b"]
