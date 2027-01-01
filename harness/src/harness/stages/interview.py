"""The bounded, structured interview of Stage 1a (concept §6.1, T-630): how its
rounds run, what the user's decisions mean and how a round is saved. Also read
by the worker and the UI, which check answers and show saved rounds."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

from harness.contracts import (
    InterviewAnswers,
    InterviewRound,
    ItemDecision,
    OpenQuestions,
    QuestionItem,
    render_open_questions_md,
)
from harness.core.callbacks import ignore
from harness.core.errors import StageError


@dataclass(frozen=True)
class LoopResult:
    """What a bounded interview produced: the last round's questions, one
    resolution text per round (Q/A pairs, accepted suggestions, corrections,
    plus a documented-assumptions entry on exhaustion), and the ids of
    assumptions no longer in force (rejected or corrected)."""

    questions: OpenQuestions
    resolutions: list[str]
    rejected_assumptions: frozenset[str]
    # rounds in which the user was actually asked (the shared cap, T-720)
    rounds_asked: int = 0


def _need_answer(item: QuestionItem, decision: str | None) -> StageError:
    return StageError(
        f"no valid answer for blocking item {item.id} ({item.text!r}): got "
        f"{decision or 'nothing'}; a blocking question needs an `answer` with text or `defer`"
    )


@dataclass
class _Routed:
    """Where the decisions of one round went."""

    on_decision: Callable[[str], None]
    lines: list[str] = field(default_factory=list[str])
    # assumptions promoted to blocking questions for the next round
    promoted: list[QuestionItem] = field(default_factory=list[QuestionItem])
    # assumption ids no longer in force
    out_of_force: set[str] = field(default_factory=set[str])
    transcript: list[str] = field(default_factory=list[str])

    def blocking(self, item: QuestionItem, d: ItemDecision | None) -> None:
        if d is None or d.decision not in ("answer", "defer"):
            raise _need_answer(item, d.decision if d else None)
        if d.decision == "defer":
            self.lines.append(f"Q: {item.text}\nA: (deferred to a later increment)")
            self.transcript.append(f"- {item.id}: deferred to a later increment")
            self.on_decision(f"question {item.id} deferred to a later increment: {item.text}")
            return
        if not d.text.strip():
            raise _need_answer(item, "an empty answer")
        self.lines.append(f"Q: {item.text}\nA: {d.text}")
        self.transcript.append(f"- {item.id}: {d.text}")

    def assumption(self, item: QuestionItem, d: ItemDecision | None) -> None:
        decision = d.decision if d else "accept"
        if decision == "reject":
            self._reject(item)
        elif decision == "answer" and d is not None and d.text.strip():
            self.out_of_force.add(item.id)
            self.lines.append(f"Assumption {item.id} corrected: {item.text} -> {d.text}")
            self.transcript.append(f"- {item.id}: corrected to: {d.text}")
        elif decision == "defer":
            self.transcript.append(f"- {item.id}: deferred to a later increment")
            self.on_decision(f"assumption {item.id} deferred to a later increment: {item.text}")
        else:
            self.transcript.append(f"- {item.id}: accepted")

    def _reject(self, item: QuestionItem) -> None:
        self.out_of_force.add(item.id)
        self.promoted.append(
            QuestionItem(
                id=f"Q-{item.id}",
                severity=item.severity,
                text=(
                    f'The assumption "{item.text}" ({item.id}) was rejected by the user — '
                    "what should hold instead?"
                ),
            )
        )
        self.lines.append(f"Assumption {item.id} rejected by the user: {item.text}")
        self.transcript.append(
            f"- {item.id}: REJECTED — it is now the blocking question Q-{item.id}"
        )
        self.on_decision(f"assumption {item.id} rejected: {item.text}")

    def suggestion(self, item: QuestionItem, d: ItemDecision | None) -> None:
        if d is None:
            return
        if d.decision == "accept":
            self.lines.append(f"Accepted suggestion {item.id}: {item.text}")
            self.transcript.append(f"- {item.id}: accepted")
            self.on_decision(f"suggestion {item.id} accepted: {item.text}")
        elif d.decision == "reject":
            self.transcript.append(f"- {item.id}: rejected")
            self.on_decision(f"suggestion {item.id} rejected: {item.text}")
        elif d.decision == "defer":
            self.transcript.append(f"- {item.id}: deferred to a later increment")
            self.on_decision(f"suggestion {item.id} deferred to a later increment: {item.text}")


def _apply_answers(
    questions: OpenQuestions,
    answers: InterviewAnswers,
    on_decision: Callable[[str], None],
) -> _Routed:
    """Route each item's decision."""
    known = {i.id for i in (*questions.assumptions, *questions.blocking, *questions.suggestions)}
    unknown = sorted({d.id for d in answers.items} - known)
    if unknown:
        raise StageError(f"answers address unknown interview item id(s): {unknown}")
    by_id = {d.id: d for d in answers.items}
    routed = _Routed(on_decision)
    for item in questions.blocking:
        routed.blocking(item, by_id.get(item.id))
    for item in questions.assumptions:
        routed.assumption(item, by_id.get(item.id))
    for item in questions.suggestions:
        routed.suggestion(item, by_id.get(item.id))
    return routed


def saved_round(interview: InterviewRound, answers: InterviewAnswers) -> str:
    """An answered round as `spec/interview.json` keeps it, so that it can be
    shown again."""
    return json.dumps(
        {"asked": interview.model_dump(mode="json"), "answers": answers.model_dump(mode="json")}
    )


def load_round(text: str) -> tuple[InterviewRound, InterviewAnswers]:
    saved: object = json.loads(text)
    if not isinstance(saved, dict):
        raise ValueError("not a saved round")
    parts = cast("dict[str, object]", saved)
    return (
        InterviewRound.model_validate(parts.get("asked")),
        InterviewAnswers.model_validate(parts.get("answers")),
    )


def answers_problem(interview: OpenQuestions, answers: InterviewAnswers) -> str | None:
    """Why the interview would refuse `answers`, or `None`."""
    try:
        _apply_answers(interview, answers, ignore)
    except StageError as exc:
        return str(exc)
    return None


def run_bounded_resolution_loop(
    *,
    generate_questions: Callable[[str], OpenQuestions],
    ask_user: Callable[[InterviewRound], InterviewAnswers],
    max_rounds: int,
    on_decision: Callable[[str], None] | None = None,
    first_round: OpenQuestions | None = None,
    part: str = "first",
) -> LoopResult:
    """Repeatedly generate structured questions and resolve the items via
    `ask_user`, until no blocking item remains or `max_rounds` is exhausted
    — in which case explicit assumptions are recorded instead, guaranteeing
    termination (concept §6.1).

    `generate_questions` receives the accumulated transcript of prior
    rounds' questions and answers (empty string on the first round) so the
    model actually incorporates the user's answers (T-350). The user gets
    exactly `max_rounds` answer opportunities before exhaustion. An
    assumption the user rejects becomes a blocking question of the next
    round (T-630); the harness carries it even if the model does not.
    `first_round` supplies the first round's questions without a model call
    (readiness gaps, T-720)."""
    decide: Callable[[str], None] = on_decision or ignore
    resolutions: list[str] = []
    transcript = ""
    questions = OpenQuestions()
    blocking: list[QuestionItem] = []
    promoted: list[QuestionItem] = []
    rejected: set[str] = set()
    asked = 0

    for round_number in range(1, max_rounds + 1):
        questions = (
            first_round
            if round_number == 1 and first_round is not None
            else generate_questions(transcript)
        )
        present = {
            i.id for i in (*questions.assumptions, *questions.blocking, *questions.suggestions)
        }
        carried = [p for p in promoted if p.id not in present]
        blocking = [*questions.blocking, *carried]
        questions = questions.model_copy(update={"blocking": blocking})
        promoted = []
        if not blocking:
            return LoopResult(questions, resolutions, frozenset(rejected), asked)

        asked += 1
        answers = ask_user(InterviewRound(**questions.model_dump(), round=round_number, part=part))
        routed = _apply_answers(questions, answers, decide)
        promoted = routed.promoted
        rejected |= routed.out_of_force
        resolutions.append("\n".join(routed.lines) or "(no further resolutions this round)")
        transcript += (
            f"\n\n## Round {round_number}\nQuestions:\n{render_open_questions_md(questions)}"
            "\n\nAnswers:\n" + "\n".join(routed.transcript)
        )

    unresolved = [*blocking, *promoted]
    assumptions = "\n".join(f"- {item.text}" for item in unresolved)
    resolutions.append(f"Assumptions recorded after exhausting brainstorm rounds:\n{assumptions}")
    return LoopResult(questions, resolutions, frozenset(rejected), asked)
