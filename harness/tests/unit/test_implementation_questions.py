"""Questions and escalations of the implementation phase come with answers to
choose from and a recommendation (PBH-94)."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness
from harness.cli import app
from harness.contracts import EscalationProposals, OpenQuestion, ResolutionReport
from harness.core.errors import EscalationRequired
from harness.drift import drift_proposals
from harness.folder import ProjectFolder
from harness.journal import (
    EscalationRecord,
    answer_questions,
    latest_escalation_for,
    record_escalation,
)
from harness.ui.progress import describe_escalation
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_reviewer import ScriptedReviewer, finding
from tests.fakes.scripts import FIXED, coding, result_of
from tests.fakes.stages import make_dialogue_stage as make_stage

TEMPLATES = Path(harness.__file__).parent / "prompt_templates" / "v1"

STORE = {
    "question": "Which store?",
    "options": [
        {"text": "SQLite", "consequence": "one file", "recommended": False},
        {"text": "Postgres", "consequence": "a server", "recommended": True},
    ],
}


def _asked(tmp_path: Path, *questions: object):  # noqa: ANN202
    stage, folder = make_stage(tmp_path, ScriptedReviewer([]))
    agent = coding(ScriptedRun(agent_ok("blocked", open_questions=list(questions))))
    with pytest.raises(EscalationRequired) as raised:
        stage.run(folder, agent, "")
    return stage, folder, str(raised.value)


def _record(folder: ProjectFolder) -> EscalationRecord:
    record = latest_escalation_for(folder, "T-010")
    assert record is not None
    return record


def test_a_question_keeps_its_answers_and_the_recommendation(tmp_path: Path) -> None:
    _stage, folder, message = _asked(tmp_path, STORE, "Which port?")

    store, port = _record(folder).questions
    assert [o.text for o in store.ordered_options()] == ["Postgres", "SQLite"]
    assert port == OpenQuestion(question="Which port?")
    assert "Which store?; Which port?" in _record(folder).context
    assert "--answer" in message
    written = folder.journal_escalations_md.read_text(encoding="utf-8")
    assert "2. Which port?" in written and "1) Postgres (recommended)" in written


def test_numbers_are_offered_when_every_question_has_answers(tmp_path: Path) -> None:
    _stage, _folder, message = _asked(tmp_path, STORE)

    assert "--choose N" in message


@pytest.mark.parametrize("questions", [["Which port?"], [STORE, "Which port?"]])
def test_numbers_are_not_offered_for_a_question_without_answers(
    tmp_path: Path, questions: list[object]
) -> None:
    _stage, _folder, message = _asked(tmp_path, *questions)

    assert "--answer" in message and "--choose" not in message


def test_chosen_and_own_answers_reach_the_next_session_with_their_questions(
    tmp_path: Path,
) -> None:
    stage, folder, _message = _asked(tmp_path, STORE, "Which port?")

    answer_questions(folder, "T-010", [1, " 8080 "], FIXED)
    agent = FakeCodingAgent([ScriptedRun(agent_ok("done")) for _ in range(4)])
    stage.run(folder, agent, "")

    expected = (
        "Question: Which store?\nAnswer: Postgres — a server\nQuestion: Which port?\nAnswer: 8080"
    )
    assert _record(folder).resolution == expected
    assert _record(folder).questions[0].question == "Which store?"
    assert expected in agent.calls[0][1]


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ([1], "each of the 2"),
        ([3, "x"], "choose 1 to 2"),
        ([0, "x"], "choose 1 to 2"),
        ([1, 1], "no proposed answers"),
        ([1, "  "], "question 2 is empty"),
    ],
)
def test_an_unusable_answer_leaves_the_escalation_open(
    tmp_path: Path, answers: list[int | str], message: str
) -> None:
    _stage, folder, _message = _asked(tmp_path, STORE, "Which port?")

    with pytest.raises(ValueError, match=message):
        answer_questions(folder, "T-010", answers, FIXED)

    assert _record(folder).resolution is None


def test_there_is_nothing_to_answer_without_an_open_question(tmp_path: Path) -> None:
    _stage, folder, _message = _asked(tmp_path, STORE)
    answer_questions(folder, "T-010", [1], FIXED)

    with pytest.raises(ValueError, match="no open escalation"):
        answer_questions(folder, "T-010", [1], FIXED)
    record_escalation(
        folder, EscalationRecord(timestamp=FIXED, kind="k", ticket="T-020", context="c")
    )
    with pytest.raises(ValueError, match="no questions"):
        answer_questions(folder, "T-020", [1], FIXED)


def test_status_and_resolve_show_and_take_the_numbers(tmp_path: Path) -> None:
    _stage, folder, _message = _asked(tmp_path, STORE, STORE | {"question": "And for tests?"})
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML)
    project = ["--project", str(folder.root)]
    runner = CliRunner()

    shown = runner.invoke(app, ["status", *project]).output
    assert "question 1: Which store?" in shown
    assert "answer 1: Postgres (recommended) — a server" in shown
    assert "answer 2: SQLite — one file" in shown

    one = runner.invoke(app, ["resolve", *project, "--ticket", "T-010", "--choose", "1"])
    assert one.exit_code == 1 and "each of the 2" in one.output
    both = ["--choose", "1", "--choose", "2"]
    done = runner.invoke(app, ["resolve", *project, "--ticket", "T-010", *both])
    assert done.exit_code == 0, done.output
    assert _record(folder).resolution is not None
    assert "Answer: SQLite" in str(_record(folder).resolution)


def test_only_one_proposal_can_be_chosen(tmp_path: Path) -> None:
    reviewer = ScriptedReviewer([result_of(finding("F-001", "major", "x"))])
    stage, folder = make_stage(tmp_path, reviewer, max_rounds=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, coding(ScriptedRun(agent_ok("r1"))), "")
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML)
    project = ["--project", str(folder.root)]
    runner = CliRunner()

    assert [p.action for p in _record(folder).proposals if p.recommended] == ["change_approach"]
    assert "Retry with a different approach (recommended)" in (
        runner.invoke(app, ["status", *project]).output
    )
    two = runner.invoke(
        app, ["resolve", *project, "--ticket", "T-010", "--choose", "1", "--choose", "2"]
    )
    assert two.exit_code == 1 and "choose one proposal" in two.output
    one = runner.invoke(app, ["resolve", *project, "--ticket", "T-010", "--choose", "4"])
    assert one.exit_code == 0, one.output


def _proposals(*recommended: object) -> EscalationProposals:
    return EscalationProposals.model_validate(
        {
            "proposals": [
                {"id": n, "title": "t", "description": "d", "recommended": value}
                for n, value in enumerate(recommended, start=1)
            ]
        }
    )


def test_at_most_one_proposal_is_recommended() -> None:
    assert [p.recommended for p in _proposals(True, None).proposals] == [True, False]
    assert [p.recommended for p in _proposals(True, True).proposals] == [True, False]
    assert [p.recommended for p in _proposals("maybe", "True").proposals] == [False, True]


def test_new_tickets_are_recommended_for_differences_of_the_final_check() -> None:
    proposals = drift_proposals([finding("F-001", "major", "x")])

    assert [p.recommended for p in proposals] == [True, False]


def test_a_report_with_odd_questions_is_still_read() -> None:
    report = ResolutionReport.model_validate(
        {
            "open_questions": [
                "  ",
                {"text": "Which?", "options": [{"text": "only one"}]},
                "Why?",
                {"question": "  "},
                {"q": "When?"},
            ]
        }
    )

    assert report.open_questions == [
        OpenQuestion(question="Which?"),
        OpenQuestion(question="Why?"),
        OpenQuestion(question='{"q": "When?"}'),
    ]
    assert "- Which?\n- Why?" in report.render()


@pytest.mark.parametrize(
    "name",
    ["implement_bootstrap", "implement_round", "epic_close", "epic_acceptance_test_write"],
)
def test_every_prompt_whose_questions_reach_the_user_asks_for_answers(name: str) -> None:
    text = (TEMPLATES / f"{name}.md").read_text(encoding="utf-8")

    assert '"recommended": true' in text and "2 to 4 different answers" in text


def test_question_texts_are_redacted_for_the_page() -> None:
    secret = "sk-ant-api03-" + "a1B2c3D4" * 8
    record = EscalationRecord(
        timestamp=FIXED,
        kind="ambiguity",
        ticket="T-010",
        context="c",
        questions=[OpenQuestion.model_validate(f"Use {secret}?")],
    )

    assert secret not in str(describe_escalation(record))


def test_a_record_written_before_still_loads() -> None:
    old = EscalationRecord.model_validate(
        {
            "timestamp": FIXED.isoformat(),
            "kind": "review_exhausted",
            "ticket": "T-010",
            "context": "c",
            "proposals": [{"id": 1, "title": "t", "description": "d"}],
        }
    )

    assert old.questions == [] and old.proposals[0].recommended is False
