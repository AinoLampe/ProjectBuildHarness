"""What the page sends: one model per request."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from harness.contracts import InterviewAnswers
from harness.ui import documents


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChangeBody(Body):
    path: list[str]
    value: object = None
    unset: bool = False


class ChangesBody(Body):
    changes: list[ChangeBody] = []


class DocumentBody(Body):
    name: documents.DocumentName
    text: str
    fingerprint: str | None


class PreviewBody(ChangesBody):
    documents: list[DocumentBody] = []


class SaveBody(PreviewBody):
    fingerprint: str | None


class ApplyBody(ChangesBody):
    # None: no preset, the balanced default models
    name: str | None


class SavePresetBody(ChangesBody):
    name: str
    description: str = ""
    overwrite: bool = False


class DeleteBody(Body):
    name: str


class StartBody(Body):
    from_stage: str | None = None


class AnswersBody(Body):
    id: str
    answers: InterviewAnswers


class RequestBody(Body):
    id: str


class DiffBody(RequestBody):
    text: str


class DecisionBody(RequestBody):
    decision: Literal["approve", "edit", "reject"]
    edited_artifact: str | None = None
    feedback: str | None = None


class ResolveBody(Body):
    ticket: str | None
    # which question this answers: a newer one is not answered by an old page
    timestamp: str
    answer: str | None = None
    choose: int | None = None
    # one per question, in their order: a proposed answer's number or a text
    answers: list[int | str] | None = None


class PhaseBody(Body):
    phase: str
