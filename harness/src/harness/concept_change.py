"""A change to the approved concept that the guidelines stage proposes
(PBH-47). It is kept in `journal/concept-change.json` until the user has
answered; `spec/concept.md` is only changed with their approval."""

import difflib
import hashlib
import re
from pathlib import Path

from pydantic import BaseModel

from harness.folder import ProjectFolder

_FILE = "concept-change.json"
_HEADER = re.compile(r"\A<!--.*?-->\n\n", re.DOTALL)


class ConceptChange(BaseModel):
    conflict: str
    resolution: str
    revised_concept: str
    # hash of the concept the change was proposed for
    base: str
    rejected: bool = False
    # once rejected: what every later guidelines prompt is told, and whether
    # the guidelines have been written with it
    instruction: str = ""
    adapted: bool = False


def concept_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def change_path(folder: ProjectFolder) -> Path:
    return folder.journal_dir / _FILE


def read_change(folder: ProjectFolder) -> ConceptChange | None:
    raw = folder.read_json(change_path(folder), required=False)
    return ConceptChange.model_validate(raw) if raw else None


def write_change(folder: ProjectFolder, change: ConceptChange) -> None:
    folder.write_json_atomic(change_path(folder), change.model_dump(mode="json"))


def drop_change(folder: ProjectFolder) -> None:
    change_path(folder).unlink(missing_ok=True)


def approval_text(concept: str, change: ConceptChange) -> str:
    """What the user is shown: why and what, then the changed concept."""
    diff = "\n".join(
        difflib.unified_diff(
            concept.splitlines(),
            change.revised_concept.splitlines(),
            "approved concept",
            "changed concept",
            lineterm="",
        )
    )
    header = (
        "The guidelines stage proposes to change the approved concept.\n"
        f"Conflict: {change.conflict}\nResolution: {change.resolution}\n\n{diff}"
    ).replace("-->", "-- >")
    return f"<!--\n{header}\n-->\n\n{change.revised_concept}"


def without_header(text: str) -> str:
    return _HEADER.sub("", text, count=1)


def keep_concept_instruction(change: ConceptChange, feedback: str) -> str:
    return (
        "The user rejected a change to the concept. The concept stays exactly as it is: "
        "write guidelines that fit it.\n"
        f"The conflict was: {change.conflict}\nWhat the user said: {feedback}"
    )
