"""What can go wrong with a request, and the status and kind it is answered
with."""

from collections.abc import Callable
from typing import cast

from pydantic import ValidationError
from starlette.responses import JSONResponse

from harness import config_store
from harness.config_store import InvalidChanges
from harness.core.errors import HarnessError
from harness.file_store import EditConflict
from harness.presets import PresetError, PresetExists
from harness.ui.runs import Locked, RunRefused


class NotReady(HarnessError):
    def __init__(self, missing: list[str]) -> None:
        super().__init__(f"before a run can start, set up: {', '.join(missing)}")
        self.missing = missing


class Incomplete(HarnessError):
    """A reply the run would refuse; the request stays open."""


class PartialSave(HarnessError):  # reads as what happened
    pass


def issues_of(issues: object) -> list[dict[str, str]]:
    return [
        {"field": i.field, "message": i.message}
        for i in cast("list[config_store.ConfigIssue]", issues)
    ]


def _extra_of_changes(error: Exception) -> dict[str, object]:
    return {"issues": issues_of(cast(InvalidChanges, error).issues)}


def _extra_of_not_ready(error: Exception) -> dict[str, object]:
    return {"missing": cast(NotReady, error).missing}


def _nothing_extra(_error: Exception) -> dict[str, object]:
    return {}


_Extra = Callable[[Exception], dict[str, object]]
# the first row that fits wins, so a subclass stands before its base
_FAILURES: tuple[tuple[type[Exception] | tuple[type[Exception], ...], int, str, _Extra], ...] = (
    (ValidationError, 400, "request", _nothing_extra),
    (InvalidChanges, 422, "invalid", _extra_of_changes),
    (EditConflict, 409, "conflict", _nothing_extra),
    (Locked, 423, "locked", _nothing_extra),
    (Incomplete, 422, "incomplete", _nothing_extra),
    (RunRefused, 409, "run", _nothing_extra),
    (NotReady, 422, "not_ready", _extra_of_not_ready),
    (PartialSave, 409, "partial", _nothing_extra),
    (PresetExists, 409, "exists", _nothing_extra),
    (PresetError, 400, "preset", _nothing_extra),
    ((HarnessError, OSError), 422, "config", _nothing_extra),
)


def response_for(error: Exception) -> JSONResponse | None:
    """The answer for `error`; `None` if it is not one the page is told about."""
    for kinds, status, kind, extra in _FAILURES:
        if isinstance(error, kinds):
            message = (
                "the request is not understood"
                if isinstance(error, ValidationError)
                else str(error)
            )
            return JSONResponse({"kind": kind, "error": message, **extra(error)}, status)
    return None
