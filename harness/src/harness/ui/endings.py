"""What the run page says and offers after a run has ended (PBH-91).

The page only shows this: which options fit is decided here, from the way the
run ended (`outcome.py`), the stage it ended in and the state of the project.
Only options that work in that state are offered, the recommended one first.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from harness import config_store
from harness.outcome import Kind
from harness.ui.form import FIELDS, GROUPS
from harness.ui.progress import REBUILD
from harness.ui.stages import PIPELINE

Action = Literal["resume", "rebuild", "settings", "document", "answer", "phase", "log", "copy"]


@dataclass(frozen=True)
class Option:
    action: Action
    label: str
    # what is kept, what is done again, whether earlier answers are asked again
    effect: str
    # the stage, settings group, document or phase the action is about
    target: str | None = None
    command: str | None = None


_REBUILDS = {stage.id: stage.rebuild_from for stage in PIPELINE}
_KEPT = (
    "Finished stages, tickets and answered interview rounds are kept; what did not finish is "
    "done again."
)


def _retried(stage: str | None) -> str:
    """What "Try again" repeats after an unreadable answer: only the concept
    stage records Claude's steps, every other stage starts over."""
    if stage == "concept":
        return (
            "Repeats only Claude's last step. Answered interview rounds are kept and not "
            "asked again."
        )
    if stage is None or stage == "implement":
        return _KEPT
    return f"Runs the {stage} stage again. Approved stages and answered rounds are kept."


def settings_group(field: str) -> str:
    """The group of the settings page that shows the config field `field`."""
    if field.split(".")[0] in ("models", "runtime", ""):
        return "models"
    for path, meta in FIELDS.items():
        if field == path or field.startswith(f"{path}."):
            return meta.group
    section = field.split(".")[0]
    return next(
        (meta.group for path, meta in FIELDS.items() if path.split(".")[0] == section), "models"
    )


def _config_group(project: Path, messages: Sequence[str]) -> str:
    """The group with the error: of the config file, else of the field a
    message names."""
    issues = config_store.load(project / "harness.config.yaml").issues
    if issues:
        return settings_group(issues[0].field)
    text = " ".join(messages)
    named = [path for path in FIELDS if re.search(rf"\b{re.escape(path)}\b", text)]
    return settings_group(named[0]) if named else "models"


def _command(project: Path, verb: str, extra: str = "") -> str:
    path = str(project)
    if not re.fullmatch(r"[\w./\\:~-]+", path):
        path = f'"{path}"'
    return f"harness {verb} --project {path}{extra}"


class _Options:
    """The options that work now; asking for one that does not gives nothing."""

    def __init__(
        self,
        project: Path,
        stage: str | None,
        messages: Sequence[str],
        progress: dict[str, Any],
        missing: Sequence[str],
        holder: str | None,
    ) -> None:
        self.project = project
        self.stage = stage
        self.messages = messages
        self.progress = progress
        self.startable = not missing and holder is None
        self.editable = holder is None  # a run locks the settings

    def resume(self, label: str = "Continue the run", effect: str = _KEPT) -> Option | None:
        if not self.startable:
            return None
        return Option("resume", label, effect, command=_command(self.project, "run"))

    def rebuild(self) -> Option | None:
        stage = _REBUILDS.get(self.stage or "")
        if stage is None or not self.startable or not self.progress.get("started"):
            return None
        again = (
            " The interview starts again, so earlier questions are asked again."
            if stage in ("requirements", "concept")
            else ""
        )
        return Option(
            "rebuild",
            f"Rebuild from {stage}",
            f"Moves {REBUILD[stage]} to spec/.invalidated/ and makes them again.{again}",
            stage,
            _command(self.project, "run", f" --from {stage}"),
        )

    def settings(self, group: str, effect: str) -> Option | None:
        if not self.editable:
            return None
        name = GROUPS[group].lower()
        return Option("settings", f"Open the {name} settings", effect, group)

    def document(self, name: str) -> Option | None:
        if not self.editable:
            return None
        effect = (
            "Changed requirements start a new increment: the earlier results are archived and "
            "the interview starts again."
            if name == "requirements"
            else "Instructions are used by the steps that still run; approved stages stay."
        )
        return Option("document", f"Edit the {name}", effect, name)

    def answer(self) -> Option | None:
        state = cast("dict[str, Any]", self.progress.get("state") or {})
        escalations = cast("list[dict[str, Any]]", state.get("escalations") or [])
        if not escalations:
            return None
        # a run-level escalation has no ticket
        ticket = escalations[0].get("ticket")
        which = f" --ticket {ticket}" if ticket else ""
        return Option(
            "answer",
            "Answer the open questions",
            "Your answers are used by the next run. Finished work is kept.",
            command=_command(self.project, "resolve", f'{which} --answer "..."'),
        )

    def phase(self) -> Option | None:
        waiting = cast("dict[str, str] | None", self.progress.get("next_phase"))
        if not waiting or not self.editable:
            return None
        return Option(
            "phase",
            f"Activate the next phase: {waiting['name']}",
            "Adds the tickets of that phase; what is implemented stays. Resume afterwards.",
            waiting["id"],
            _command(self.project, "phase", f" --activate {waiting['id']}"),
        )

    def log(self) -> Option:
        return Option(
            "log",
            "Show the run log",
            "Lists every call to Claude with its tokens and cost. Changes nothing.",
            command=_command(self.project, "log"),
        )

    def copy(self) -> Option | None:
        if not self.messages:
            return None
        return Option("copy", "Copy the technical details", "For a report. Changes nothing.")


def _finished(o: _Options) -> list[Option | None]:
    return [o.document("requirements"), o.log()]


def _finished_with_warnings(o: _Options) -> list[Option | None]:
    return [o.answer(), o.document("requirements"), o.log(), o.copy()]


def _escalation(o: _Options) -> list[Option | None]:
    blocked = " What depends on an open question stays blocked."
    return [o.answer(), o.resume(effect=_KEPT + blocked), o.log()]


def _phase_boundary(o: _Options) -> list[Option | None]:
    phase = o.phase()
    return [phase, None if phase else o.resume(), o.log()]


def _usage_limit(o: _Options) -> list[Option | None]:
    return [
        o.resume(effect=_KEPT + " It works once the limit has reset."),
        o.settings("models", "A model that uses less of your limit."),
        o.log(),
    ]


def _budget_reached(o: _Options) -> list[Option | None]:
    return [
        o.settings("budget", "Raise the limit per run; nothing else changes."),
        o.resume(effect=_KEPT + " The next run has a new budget."),
        o.log(),
    ]


def _rejected_twice(o: _Options) -> list[Option | None]:
    return [
        o.document("requirements"),
        o.document("instructions"),
        o.resume(effect="The rejected result is made again, with your feedback."),
        o.log(),
    ]


def _preflight_failed(o: _Options) -> list[Option | None]:
    sandbox = re.search(r"docker|image|sandbox", " ".join(o.messages), re.IGNORECASE)
    group = "sandbox" if sandbox else "models"
    return [
        o.resume(),
        o.settings(group, "Change what the check found wrong."),
        o.log(),
        o.copy(),
    ]


def _container_unavailable(o: _Options) -> list[Option | None]:
    return [
        o.resume(effect=_KEPT + " No review round was used."),
        o.settings("sandbox", "Choose the container image and how it is used."),
        o.log(),
        o.copy(),
    ]


def _call_failed(o: _Options) -> list[Option | None]:
    return [
        o.resume("Try again", _KEPT + " No review round was used."),
        o.settings("models", "Choose how Claude is reached, or another model."),
        o.log(),
        o.copy(),
    ]


def _unusable_answer(o: _Options) -> list[Option | None]:
    return [
        o.resume("Try again", _retried(o.stage)),
        o.rebuild(),
        o.settings(
            "models",
            "If it happens again: choose another model for this stage, then try again.",
        ),
        o.log(),
        o.copy(),
    ]


def _invalid_config(o: _Options) -> list[Option | None]:
    return [
        o.settings(
            _config_group(o.project, o.messages),
            "Correct the value that is named; nothing else changes.",
        ),
        o.resume(),
        o.copy(),
        o.log(),
    ]


def _harness_error(o: _Options) -> list[Option | None]:
    return [o.resume("Try again"), o.rebuild(), o.log(), o.copy()]


def _unexpected_error(o: _Options) -> list[Option | None]:
    return [o.resume("Try again"), o.log(), o.copy()]


def _stopped(o: _Options) -> list[Option | None]:
    return [o.resume(), o.rebuild(), o.log()]


def _resume(o: _Options) -> list[Option | None]:
    return [o.resume(), o.log(), o.copy()]


@dataclass(frozen=True)
class Ending:
    """What the page says and offers for one way a run can end."""

    headline: str
    # what happened and what to do
    explanation: str
    offered: Callable[[_Options], list[Option | None]]


ENDINGS: dict[Kind, Ending] = {
    "finished": Ending(
        "Finished.",
        "The project is built. To change it, edit the requirements and start again.",
        _finished,
    ),
    "finished_with_warnings": Ending(
        "Finished, with open points.",
        "The run is finished, but not everything is settled. Read the points below.",
        _finished_with_warnings,
    ),
    "escalation": Ending(
        "Stopped: a decision of yours is needed.",
        (
            "The harness cannot decide something on its own. Answer the questions below, "
            "then resume."
        ),
        _escalation,
    ),
    "phase_boundary": Ending(
        "The active phase is implemented.",
        "Everything of the active phase is implemented. Activate the next phase, then resume.",
        _phase_boundary,
    ),
    "usage_limit": Ending(
        "Paused: the usage limit of the Claude subscription was reached.",
        (
            "Your Claude subscription takes no more calls for now. Resume when the limit has "
            "reset. Finished work is kept."
        ),
        _usage_limit,
    ),
    "budget_reached": Ending(
        "Stopped: the budget of this run is reached.",
        (
            "The next call could cost more than the limit per run allows. Raise the limit if "
            "you want, or resume: the next run has a budget of its own."
        ),
        _budget_reached,
    ),
    "rejected_twice": Ending(
        "Stopped: the result was rejected a second time.",
        (
            "A result was rejected, made again and rejected again. Change the requirements "
            "or the instructions, then resume."
        ),
        _rejected_twice,
    ),
    "preflight_failed": Ending(
        "Stopped: a check before the run failed.",
        (
            "A check before the run found that it cannot work, so no paid call was made. Fix "
            "what is named below, then resume."
        ),
        _preflight_failed,
    ),
    "container_unavailable": Ending(
        "Stopped: Docker or the container image is not available.",
        (
            "Tests and commands run in a container, and it cannot be started. Start Docker "
            "or build the image as named below, then resume."
        ),
        _container_unavailable,
    ),
    "call_failed": Ending(
        "Stopped: a call to Claude failed.",
        (
            "A call to Claude gave no answer. Check the API key or your Claude login and the "
            "reason below, then resume."
        ),
        _call_failed,
    ),
    "unusable_answer": Ending(
        "Stopped: Claude's answer could not be used.",
        (
            "Claude answered in a form the harness cannot read. There is nothing for you to "
            "correct: try again. Finished work is kept."
        ),
        _unusable_answer,
    ),
    "project_not_ready": Ending(
        "Stopped: the project is not ready.",
        (
            "Something in the project is in the way. Do what is named below, for example "
            "commit your changes, then resume."
        ),
        _resume,
    ),
    "files_changed": Ending(
        "Stopped: files of the harness were changed during a run that was killed.",
        (
            "Files of the harness were changed during a run that was killed. Look at the "
            "files named below, then resume."
        ),
        _resume,
    ),
    "invalid_config": Ending(
        "Stopped: the settings are not valid.",
        "The harness cannot use the settings. Correct them, then resume.",
        _invalid_config,
    ),
    "harness_error": Ending(
        "Stopped: the run failed.",
        (
            "A step of the run failed. The technical details name the cause. Trying again "
            "keeps the finished work."
        ),
        _harness_error,
    ),
    "unexpected_error": Ending(
        "Stopped: an unexpected error.",
        (
            "The harness stopped on an error it does not know. Finished work is kept. Try "
            "again; if it happens again, report the technical details."
        ),
        _unexpected_error,
    ),
    "project_busy": Ending(
        "Not started: another run is working on this project.",
        "Another run holds this project. Wait until it has ended, or stop it, then start again.",
        _unexpected_error,
    ),
    "stopped": Ending(
        "Stopped. Finished stages and tickets are kept.",
        "You stopped the run. Finished stages and tickets are kept. Resume when you like.",
        _stopped,
    ),
}
# a kind this version does not know
_UNKNOWN = Ending("", "", _resume)


def describe(
    kind: str,
    *,
    project: Path,
    stage: str | None,
    messages: Sequence[str],
    progress: dict[str, Any],
    missing: Sequence[str],
    holder: str | None,
) -> dict[str, Any]:
    """`headline`, `explanation` and `options` of a run that ended as `kind`."""
    options = _Options(project, stage, messages, progress, missing, holder)
    ending = ENDINGS.get(cast(Kind, kind), _UNKNOWN)
    return {
        "headline": ending.headline,
        "explanation": ending.explanation,
        "options": [vars(option) for option in ending.offered(options) if option is not None],
    }
