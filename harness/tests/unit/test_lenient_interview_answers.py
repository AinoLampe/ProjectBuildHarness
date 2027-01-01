"""A model answer in a slightly different format does not stop the run
(PBH-85): plain sentences become items, and the one repeat request carries the
task and the expected format."""

import json
from pathlib import Path

import pytest

from harness.adapters.text import TextStageAdapter
from harness.contracts import (
    ConsolidationVerdict,
    ItemDecision,
    OpenQuestions,
    parse_structured,
)
from harness.core.errors import StageError, UnusableAnswer
from harness.outcome import outcome_of_error
from harness.prompts import render_prompt
from tests.fakes.fake_interview import ALL_READY_JSON, NO_BLOCKING_JSON, scripted_answers
from tests.fakes.fake_text import FakeTextAdapter, gen
from tests.fakes.projects import seeded_folder
from tests.fakes.scripts import READY_CONCEPT_WITH_PHASING
from tests.fakes.stages import make_concept_stage as make_stage

SENTENCES = [
    "§9 says 'Nothing is defined'; name the default so the decision stays unambiguous.",
    "§5 says slugify is 'also used'; make that an explicit requirement.",
    "§2 says 'Standard unittest'; keep unittest and name it.",
    "The §10 verification forgets the folder creation in the test run.",
    "test_cli.py should invoke the module so the path and name are not both hard-coded.",
    "Windows users often run PowerShell; do not only give POSIX PYTHONPATH commands.",
    "AMB-6 (stdout encoding) deserves a note in the README.",
    "Remove the 'Not classified' section; it is not a requirement.",
    "Add a data-model row for the CLI's exit codes; it is an explicit boundary.",
    "Specify what slug does with empty or punctuation-only titles.",
]


@pytest.mark.parametrize(
    ("field", "prefix"), [("suggestions", "S"), ("assumptions", "A"), ("blocking", "Q")]
)
def test_plain_sentences_become_items_with_their_own_ids(field: str, prefix: str) -> None:
    questions = parse_structured(json.dumps({field: SENTENCES}), OpenQuestions)

    items = getattr(questions, field)
    assert [item.id for item in items] == [f"{prefix}-{n}" for n in range(1, 11)]
    assert [item.text for item in items] == SENTENCES
    assert {item.severity for item in items} == {"med"}


def test_generated_ids_avoid_the_ids_of_the_other_entries() -> None:
    mixed = {
        "suggestions": [
            "first",
            {"id": "S-1", "text": "given"},
            {"id": " S-3 ", "text": "given too"},
            "second",
            "  ",
            "third",
        ],
        "blocking": [{"id": "S-2", "text": "an odd id elsewhere in the round"}, "a question"],
    }

    questions = OpenQuestions.model_validate(mixed)

    assert [i.id for i in questions.suggestions] == ["S-4", "S-1", "S-3", "S-5", "S-6"]
    assert [i.id for i in questions.blocking] == ["S-2", "Q-1"]


@pytest.mark.parametrize("answer", ['["a"]', '{"blocking": "a"}', '{"blocking": [1]}'])
def test_other_shapes_are_still_refused(answer: str) -> None:
    with pytest.raises(UnusableAnswer):
        parse_structured(answer, OpenQuestions)


def test_the_answer_of_the_ticket_continues_the_interview(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(READY_CONCEPT_WITH_PHASING),
            gen(json.dumps({"assumptions": [], "blocking": [], "suggestions": SENTENCES})),
            gen(ALL_READY_JSON),
        ]
    )
    stage: TextStageAdapter = adapter

    make_stage(folder, scripted_answers()).run(folder, stage, "")

    assert len(adapter.calls) == 4  # no repeat request
    assert folder.spec_concept_md.exists()


def test_the_repeat_request_has_the_task_the_format_and_the_error() -> None:
    asked: list[str] = []

    def again(prompt: str) -> str:
        asked.append(prompt)
        return '{"conflict_found": false}'

    parse_structured("nope", ConsolidationVerdict, re_ask=again, task="CHECK THE CONCEPT")

    assert len(asked) == 1
    assert "CHECK THE CONCEPT" in asked[0]
    assert '"conflict_found"' in asked[0]  # the schema
    assert "nope" in asked[0]
    assert "Expecting value" in asked[0]  # the error


def test_the_interview_repeats_its_task(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    adapter = FakeTextAdapter(script=[gen("prose"), gen("more prose")])

    with pytest.raises(UnusableAnswer) as failure:
        make_stage(folder, scripted_answers()).run(folder, adapter, "")

    assert len(adapter.calls) == 2
    assert adapter.calls[0][0] in adapter.calls[1][0]
    message = str(failure.value)
    assert message.startswith("Claude's answer could not be read, also after asking a second time.")
    assert "could not parse a valid OpenQuestions" in message
    outcome = outcome_of_error(failure.value)
    assert outcome.exit_code == 1
    assert isinstance(outcome.error, StageError)


def test_without_a_repeat_request_the_message_does_not_claim_one() -> None:
    with pytest.raises(UnusableAnswer, match=r"^Claude's answer could not be read\. Details"):
        parse_structured("nope", ConsolidationVerdict)


@pytest.mark.parametrize("name", ["brainstorm", "concept_self_review"])
def test_the_interview_prompts_show_the_format_of_all_three_lists(name: str) -> None:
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

    for item_id in ('"A-1"', '"Q-1"', '"S-1"'):
        assert f'{{"id": {item_id}' in prompt


def test_resuming_after_an_unusable_answer_keeps_the_answered_round(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    question = json.dumps({"blocking": ["Auth: cookies or JWT?"]})
    adapter = FakeTextAdapter(script=[gen(question), gen("prose"), gen("prose")])
    answered = [ItemDecision(id="Q-1", decision="answer", text="JWT")]
    with pytest.raises(UnusableAnswer):
        make_stage(folder, scripted_answers(answered)).run(folder, adapter, "")

    adapter = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING_JSON),
            gen(READY_CONCEPT_WITH_PHASING),
            gen(NO_BLOCKING_JSON),
            gen(ALL_READY_JSON),
        ]
    )
    notices: list[str] = []
    make_stage(folder, scripted_answers(), on_notice=notices.append).run(folder, adapter, "")

    assert any("continuing the saved interview (1 round(s) answered)" in n for n in notices)
    assert "JWT" in adapter.calls[0][0]
