"""The saved steps of a Stage 1a interview (PBH-29).

The concept stage is a deterministic sequence of model calls and questions to
the user. Each result is saved as soon as it is there; a stage that runs again
over the same inputs gets the saved results back, in order, and continues at
the first missing step. A question that was asked but not answered has its
saved questions and no saved answer, so it is asked again unchanged.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError

from harness.folder import DeclaredIOGuard


class InterviewStep(BaseModel):
    """One finished model call or one answered round."""

    kind: Literal["model", "answers"]
    name: str
    value: str


class InterviewProgress(BaseModel):
    """`spec/interview.json`."""

    # a hash of everything the interview was about
    inputs: str
    started: datetime
    # decisions in the journal before this interview, which are not its own
    decisions_before: int = 0
    steps: list[InterviewStep] = []
    closed: bool = False


def fingerprint(inputs: dict[str, str]) -> str:
    text = json.dumps(inputs, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_progress(text: str | None) -> InterviewProgress | None:
    """The saved progress in `text`; `None` if there is none. A damaged file
    raises `ValueError`."""
    if text is None:
        return None
    try:
        return InterviewProgress.model_validate_json(text)
    except ValidationError as exc:
        raise ValueError(f"{exc.error_count()} invalid value(s)") from exc


class Recorder:
    """Replays the saved steps and saves new ones."""

    def __init__(self, guard: DeclaredIOGuard, path: Path, progress: InterviewProgress) -> None:
        self.guard = guard
        self.path = path
        self.progress = progress
        self._position = 0
        self.save()

    def save(self) -> None:
        self.guard.write_text_atomic(self.path, self.progress.model_dump_json(indent=2))

    def step[T](
        self,
        kind: Literal["model", "answers"],
        name: str,
        produce: Callable[[], T],
        *,
        dump: Callable[[T], str],
        load: Callable[[str], T],
        replayed: Callable[[], None] | None = None,
    ) -> T:
        steps = self.progress.steps
        if self._position < len(steps):
            saved = steps[self._position]
            if (saved.kind, saved.name) == (kind, name):
                try:
                    value = load(saved.value)
                except ValueError:
                    pass  # not readable any more: do this step and the rest again
                else:
                    self._position += 1
                    if replayed is not None:
                        replayed()
                    return value
            del steps[self._position :]
        value = produce()
        steps.append(InterviewStep(kind=kind, name=name, value=dump(value)))
        self._position += 1
        self.save()
        return value

    def forget_model_calls_since_last_answer(self) -> None:
        """For a result the stage cannot use: keep the answers and have the
        model do its last part again, instead of replaying the same result."""
        steps = self.progress.steps
        while steps and steps[-1].kind == "model":
            steps.pop()
        self._position = min(self._position, len(steps))
        self.save()

    def close(self) -> None:
        self.progress.closed = True
        self.save()
