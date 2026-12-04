"""Test-first: pure loop/readiness/termination/phasing logic for Stage 1a
(T-170), independent of any adapter."""

import pytest

from harness.contracts import (
    InterviewAnswers,
    InterviewRound,
    ItemDecision,
    OpenQuestions,
    parse_structured,
)
from harness.core.errors import StageError
from harness.stages.concept import (
    extract_phasing_yaml,
    missing_readiness_items,
    run_bounded_resolution_loop,
)
from tests.fakes.fake_interview import (
    NO_BLOCKING_JSON,
    WITH_BLOCKING_JSON,
    auto_answers,
    questions_json,
    scripted_answers,
)

OPEN_QUESTIONS_WITH_BLOCKING = parse_structured(
    questions_json(
        assumptions=(("A-1", "low", "Single relational DB."),),
        blocking=(
            ("Q-1", "high", "Auth: cookies or JWT?"),
            ("Q-2", "med", "Rate limiting?"),
        ),
        suggestions=(("S-1", "low", "Add caching."),),
    ),
    OpenQuestions,
)
OPEN_QUESTIONS_NO_BLOCKING = parse_structured(NO_BLOCKING_JSON, OpenQuestions)

READY_CONCEPT = """
# Concept

## Components
Auth service, API gateway.

## Data Model
User, Project entities.

## External Interfaces
REST API, Stripe integration.

## Technology Stack
Python, Postgres.

## Data and Control Flows
Request flows through the gateway.

## Phasing
```yaml
phases:
  - id: phase-1
    name: MVP
    scope: core
    active: true
stop_after_active_phase: true
```
"""


def test_missing_readiness_items_empty_for_a_complete_concept() -> None:
    assert missing_readiness_items(READY_CONCEPT) == []


def test_missing_readiness_items_flags_absent_sections() -> None:
    incomplete = "# Concept\n\nJust some prose, no structure."
    missing = missing_readiness_items(incomplete)
    assert "component breakdown and responsibilities" in missing
    assert "technology stack" in missing


def test_extract_phasing_yaml_parses_the_fenced_block() -> None:
    phasing = extract_phasing_yaml(READY_CONCEPT)
    assert "active: true" in phasing
    assert "stop_after_active_phase: true" in phasing


def test_extract_phasing_yaml_accepts_explicit_no_phasing_statement() -> None:
    concept = "# Concept\n\n## Phasing\nNo phasing is needed for this project.\n"
    phasing = extract_phasing_yaml(concept)
    assert "phases: []" in phasing


def test_extract_phasing_yaml_raises_when_phasing_section_is_missing() -> None:
    with pytest.raises(StageError):
        extract_phasing_yaml("# Concept\n\nNo phasing section at all.")


def test_extract_phasing_yaml_rejects_multiple_active_phases() -> None:
    concept = """## Phasing
```yaml
phases:
  - id: phase-1
    name: A
    scope: x
    active: true
  - id: phase-2
    name: B
    scope: y
    active: true
stop_after_active_phase: true
```
"""
    with pytest.raises(StageError):
        extract_phasing_yaml(concept)


def test_bounded_loop_terminates_immediately_when_no_blocking_items() -> None:
    def ask_user(_round: InterviewRound) -> InterviewAnswers:
        raise AssertionError("should never be asked when there are no blocking items")

    result = run_bounded_resolution_loop(
        generate_questions=lambda _t: OPEN_QUESTIONS_NO_BLOCKING,
        ask_user=ask_user,
        max_rounds=3,
    )
    assert result.questions == OPEN_QUESTIONS_NO_BLOCKING
    assert result.resolutions == []


def test_bounded_loop_resolves_via_user_answers_until_clear() -> None:
    calls = {"n": 0}

    def generate_questions(_transcript: str) -> OpenQuestions:
        calls["n"] += 1
        return OPEN_QUESTIONS_NO_BLOCKING if calls["n"] >= 2 else OPEN_QUESTIONS_WITH_BLOCKING

    result = run_bounded_resolution_loop(
        generate_questions=generate_questions, ask_user=auto_answers, max_rounds=3
    )
    assert result.questions == OPEN_QUESTIONS_NO_BLOCKING
    assert len(result.resolutions) == 1
    # the writer sees each question next to its answer, not the answer alone
    assert "Q: Auth: cookies or JWT?\nA: n/a" in result.resolutions[0]
    assert "Q: Rate limiting?\nA: n/a" in result.resolutions[0]


def test_bounded_loop_feeds_the_prior_transcript_back_into_generation() -> None:
    calls = {"n": 0}
    transcripts: list[str] = []

    def generate_questions(transcript: str) -> OpenQuestions:
        calls["n"] += 1
        transcripts.append(transcript)
        return OPEN_QUESTIONS_NO_BLOCKING if calls["n"] >= 3 else OPEN_QUESTIONS_WITH_BLOCKING

    def ask_user(interview: InterviewRound) -> InterviewAnswers:
        answers = auto_answers(interview)
        return answers.model_copy(
            update={
                "items": [
                    i.model_copy(update={"text": "an answer"}) if i.decision == "answer" else i
                    for i in answers.items
                ]
            }
        )

    run_bounded_resolution_loop(
        generate_questions=generate_questions, ask_user=ask_user, max_rounds=3
    )

    assert transcripts[0] == ""  # nothing yet on the first round
    assert "an answer" in transcripts[1]  # round 2 sees round 1's answers...
    assert "Auth: cookies or JWT?" in transcripts[1]  # ...next to the questions
    assert "an answer" in transcripts[2]


def test_bounded_loop_always_terminates_by_recording_assumptions_on_exhaustion() -> None:
    asked: list[InterviewRound] = []

    def ask_user(interview: InterviewRound) -> InterviewAnswers:
        asked.append(interview)
        return auto_answers(interview)

    result = run_bounded_resolution_loop(
        generate_questions=lambda _t: OPEN_QUESTIONS_WITH_BLOCKING,  # would loop forever unbounded
        ask_user=ask_user,
        max_rounds=3,
    )
    assert result.questions == OPEN_QUESTIONS_WITH_BLOCKING
    assert len(asked) == 3  # the user gets exactly max_rounds opportunities (T-350)
    assert [r.round for r in asked] == [1, 2, 3]
    assert len(result.resolutions) == 4  # 3 rounds of answers + 1 documented-assumptions entry
    assert "Assumptions recorded" in result.resolutions[-1]
    assert "Auth: cookies or JWT?" in result.resolutions[-1]


def test_bounded_loop_with_max_rounds_one_still_asks_exactly_once() -> None:
    asked: list[InterviewRound] = []

    def ask_user(interview: InterviewRound) -> InterviewAnswers:
        asked.append(interview)
        return auto_answers(interview)

    result = run_bounded_resolution_loop(
        generate_questions=lambda _t: OPEN_QUESTIONS_WITH_BLOCKING,
        ask_user=ask_user,
        max_rounds=1,
    )
    assert len(asked) == 1  # previously: never asked at all (T-350 bug)
    assert len(result.resolutions) == 2  # 1 round of answers + 1 documented-assumptions entry


def round_with(
    *, assumptions: bool = True, blocking: bool = False, suggestions: bool = True
) -> OpenQuestions:
    return parse_structured(
        questions_json(
            assumptions=(("A-1", "low", "Single relational DB."),) if assumptions else (),
            blocking=(("Q-1", "high", "Auth: cookies or JWT?"),) if blocking else (),
            suggestions=(("S-1", "low", "Add caching."),) if suggestions else (),
        ),
        OpenQuestions,
    )


def test_a_rejected_assumption_becomes_a_blocking_question_of_the_next_round() -> None:
    generated = [round_with(blocking=True), round_with(), round_with(assumptions=False)]
    transcripts: list[str] = []
    seen: list[InterviewRound] = []

    def generate_questions(transcript: str) -> OpenQuestions:
        transcripts.append(transcript)
        return generated[len(transcripts) - 1]

    ask = scripted_answers(
        [
            ItemDecision(id="Q-1", decision="answer", text="JWT"),
            ItemDecision(id="A-1", decision="reject"),
            ItemDecision(id="S-1", decision="accept"),
        ],
        [ItemDecision(id="Q-A-1", decision="answer", text="Postgres")],
        asked=seen,
    )
    decisions: list[str] = []

    result = run_bounded_resolution_loop(
        generate_questions=generate_questions,
        ask_user=ask,
        max_rounds=3,
        on_decision=decisions.append,
    )

    assert "A-1: REJECTED" in transcripts[1]  # the model is told via the transcript
    # the model did not restate it; the harness carries it into round 2
    assert [q.id for q in seen[1].blocking] == ["Q-A-1"]
    assert "rejected by the user" in seen[1].blocking[0].text
    assert result.rejected_assumptions == frozenset({"A-1"})
    assert any("Q: " in r and "A: Postgres" in r for r in result.resolutions)
    assert decisions == [
        "assumption A-1 rejected: Single relational DB.",
        "suggestion S-1 accepted: Add caching.",
    ]


def test_accepted_suggestion_is_listed_for_the_writer_and_rejected_one_is_only_recorded() -> None:
    questions = parse_structured(
        questions_json(
            blocking=(("Q-1", "high", "Auth?"),),
            suggestions=(("S-1", "low", "Add caching."), ("S-2", "low", "Add a CLI.")),
        ),
        OpenQuestions,
    )
    calls = {"n": 0}

    def generate_questions(_t: str) -> OpenQuestions:
        calls["n"] += 1
        return questions if calls["n"] == 1 else OPEN_QUESTIONS_NO_BLOCKING

    decisions: list[str] = []
    result = run_bounded_resolution_loop(
        generate_questions=generate_questions,
        ask_user=scripted_answers(
            [
                ItemDecision(id="Q-1", decision="answer", text="JWT"),
                ItemDecision(id="S-1", decision="accept"),
                ItemDecision(id="S-2", decision="reject"),
            ]
        ),
        max_rounds=3,
        on_decision=decisions.append,
    )

    assert "Accepted suggestion S-1: Add caching." in result.resolutions[0]
    assert "S-2" not in result.resolutions[0]
    assert decisions == [
        "suggestion S-1 accepted: Add caching.",
        "suggestion S-2 rejected: Add a CLI.",
    ]


def test_defer_is_recorded_as_deferred_to_a_later_increment() -> None:
    calls = {"n": 0}

    def generate_questions(_t: str) -> OpenQuestions:
        calls["n"] += 1
        return round_with(blocking=True) if calls["n"] == 1 else OPEN_QUESTIONS_NO_BLOCKING

    decisions: list[str] = []
    result = run_bounded_resolution_loop(
        generate_questions=generate_questions,
        ask_user=scripted_answers(
            [ItemDecision(id="Q-1", decision="defer"), ItemDecision(id="S-1", decision="defer")]
        ),
        max_rounds=2,
        on_decision=decisions.append,
    )

    assert "deferred to a later increment" in result.resolutions[0]
    assert all("deferred to a later increment" in d for d in decisions) and len(decisions) == 2


@pytest.mark.parametrize(
    "decisions",
    [
        [],  # unanswered
        [ItemDecision(id="Q-1", decision="accept")],  # wrong decision for a blocking item
        [ItemDecision(id="Q-1", decision="answer", text="  ")],  # blank answer
    ],
)
def test_a_blocking_item_without_a_usable_answer_is_an_error(decisions: list[ItemDecision]) -> None:
    with pytest.raises(StageError, match="Q-1"):
        run_bounded_resolution_loop(
            generate_questions=lambda _t: round_with(blocking=True),
            ask_user=scripted_answers(decisions),
            max_rounds=2,
        )


def test_answers_for_unknown_item_ids_are_an_error() -> None:
    with pytest.raises(StageError, match="Q-9"):
        run_bounded_resolution_loop(
            generate_questions=lambda _t: round_with(blocking=True),
            ask_user=scripted_answers(
                [
                    ItemDecision(id="Q-1", decision="answer", text="JWT"),
                    ItemDecision(id="Q-9", decision="answer", text="?"),
                ]
            ),
            max_rounds=2,
        )


def test_open_questions_reject_duplicate_and_empty_ids() -> None:
    with pytest.raises(StageError, match="unique"):
        parse_structured(
            questions_json(assumptions=(("A-1", "low", "x"),), blocking=(("A-1", "low", "y"),)),
            OpenQuestions,
        )
    with pytest.raises(StageError):
        parse_structured('{"blocking": [{"id": " ", "text": "x"}]}', OpenQuestions)


def test_round_with_blocking_json_fixture_parses() -> None:
    assert parse_structured(WITH_BLOCKING_JSON, OpenQuestions).blocking[0].id == "Q-1"
