"""Human-in-the-loop gates (concept §11): approve / edit-then-approve /
reject, honouring per-stage policy. IO is injected so gates are fully
testable without a real terminal."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness.config import GatePolicy
from harness.core.errors import GateRejected

GateDecision = Literal["approve", "edit", "reject"]


@dataclass(frozen=True)
class GateResponse:
    decision: GateDecision
    edited_artifact: str | None = None
    feedback: str | None = None


def checked_response(decision: object, edited: object, feedback: object) -> GateResponse:
    """The user's reply to an approval request, as it reached the harness from
    outside. An edit needs the changed text and a rejection needs feedback;
    `ValueError` says what is missing."""
    match decision:
        case "approve":
            return GateResponse("approve")
        case "edit":
            if not isinstance(edited, str) or not edited.strip():
                raise ValueError("an edit needs the changed text")
            return GateResponse("edit", edited_artifact=edited)
        case "reject":
            if not isinstance(feedback, str) or not feedback.strip():
                raise ValueError("a rejection needs feedback")
            return GateResponse("reject", feedback=feedback)
        case other:
            raise ValueError(f"unknown decision {other!r}")


@dataclass(frozen=True)
class ApprovalRequest:
    """What the user is asked to decide about."""

    text: str
    stage: str
    path: Path | None = None
    # the stage was generated again after a rejection
    second_attempt: bool = False
    # rejecting this one ends the run: it was made again in this run already
    last_attempt: bool = False
    feedback: str | None = None
    rejected_text: str | None = None
    # an approved result that is to be changed (PBH-47)
    change_reason: str | None = None
    approved_before: str | None = None
    # edited files an interrupted stage replaced, and where they are (PBH-78)
    replaced_edits: tuple[str, ...] = ()


GateIO = Callable[[ApprovalRequest], GateResponse]


def apply_gate(request: ApprovalRequest, *, policy: GatePolicy, io: GateIO) -> str:
    """Apply the gate policy to `request.text`, returning the artifact to
    proceed with (the original, or the edited version). `auto_approve`
    proceeds without consulting `io` at all. A `reject` response raises
    `GateRejected` carrying the feedback."""
    artifact = request.text
    if policy == "auto_approve":
        return artifact

    response = io(request)

    if response.decision == "approve":
        return artifact
    if response.decision == "edit":
        return response.edited_artifact if response.edited_artifact is not None else artifact

    raise GateRejected(response.feedback or "gate rejected with no feedback given")
