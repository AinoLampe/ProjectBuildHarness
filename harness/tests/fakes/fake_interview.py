"""Scripted interview pieces (T-630): the structured `OpenQuestions` JSON a
fake model emits, and `ask_user` doubles that answer an `InterviewRound`."""

import json
from collections.abc import Callable, Mapping

from harness.contracts import InterviewAnswers, InterviewRound, ItemDecision

Item = tuple[str, str, str]  # (id, severity, text)


def questions_json(
    *,
    assumptions: tuple[Item, ...] = (),
    blocking: tuple[Item, ...] = (),
    suggestions: tuple[Item, ...] = (),
    options: Mapping[str, list[dict[str, object]]] | None = None,
) -> str:
    """`options` adds proposed answers to the items with those ids."""

    def dump(items: tuple[Item, ...]) -> list[dict[str, object]]:
        dumped: list[dict[str, object]] = []
        for i, sev, text in items:
            item: dict[str, object] = {"id": i, "severity": sev, "text": text}
            if options and i in options:
                item["options"] = options[i]
            dumped.append(item)
        return dumped

    return json.dumps(
        {
            "assumptions": dump(assumptions),
            "blocking": dump(blocking),
            "suggestions": dump(suggestions),
        }
    )


NO_BLOCKING_JSON = questions_json()
WITH_BLOCKING_JSON = questions_json(
    assumptions=(("A-1", "low", "Single relational DB."),),
    blocking=(("Q-1", "high", "Auth: cookies or JWT?"),),
)


AUTH_OPTIONS: list[dict[str, object]] = [
    {"text": "Session cookies", "consequence": "The server keeps state.", "recommended": False},
    {"text": "JWT", "consequence": "No server state.", "recommended": True},
    {"text": "No login", "consequence": "Anyone can use it.", "recommended": False},
]
# one question with proposed answers, one without
SURVEY_JSON = questions_json(
    assumptions=(("A-1", "low", "Single relational DB."),),
    blocking=(("Q-1", "high", "Auth: cookies or JWT?"), ("Q-2", "med", "Who runs it?")),
    options={"Q-1": AUTH_OPTIONS},
)


def readiness_json(**overrides: bool) -> str:
    """A `ReadinessSelfCheck` JSON object (T-720): all items true unless overridden."""
    items: dict[str, bool] = dict.fromkeys(
        (
            "component_breakdown",
            "data_model",
            "external_interfaces",
            "technology_stack",
            "data_control_flows",
            "phasing_decision",
        ),
        True,
    )
    items.update(overrides)
    return json.dumps({**items, "evidence": {"component_breakdown": "## Components"}})


ALL_READY_JSON = readiness_json()


def auto_answers(interview: InterviewRound) -> InterviewAnswers:
    """Answers every blocking item with `n/a` and accepts everything else."""
    items = [ItemDecision(id=i.id, decision="answer", text="n/a") for i in interview.blocking]
    items += [ItemDecision(id=i.id, decision="accept") for i in interview.assumptions]
    items += [ItemDecision(id=i.id, decision="accept") for i in interview.suggestions]
    return InterviewAnswers(items=items)


def recording_answers(
    asked: list[InterviewRound], text: str = "an answer"
) -> Callable[[InterviewRound], InterviewAnswers]:
    """Like `auto_answers`, but records every round it was asked and answers
    blocking items with `text`."""

    def ask(interview: InterviewRound) -> InterviewAnswers:
        asked.append(interview)
        answers = auto_answers(interview)
        return InterviewAnswers(
            items=[
                d.model_copy(update={"text": text}) if d.decision == "answer" else d
                for d in answers.items
            ]
        )

    return ask


def scripted_answers(
    *rounds: list[ItemDecision], asked: list[InterviewRound] | None = None
) -> Callable[[InterviewRound], InterviewAnswers]:
    """Returns the given item lists in order; running out is a test failure."""
    remaining = list(rounds)

    def ask(interview: InterviewRound) -> InterviewAnswers:
        if asked is not None:
            asked.append(interview)
        if not remaining:
            raise AssertionError(f"unexpected interview round {interview.round}")
        return InterviewAnswers(items=remaining.pop(0))

    return ask
