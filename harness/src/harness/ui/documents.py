"""The two text files the page edits (PBH-27). The page names them; it never
sends a path, so no other file can be read or written here."""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from harness.core.errors import HarnessError
from harness.file_store import EditConflict, diff_text, fingerprint, read_bytes
from harness.folder import ProjectFolder
from harness.journal import read_increment

DocumentName = Literal["requirements", "instructions"]
NAMES: tuple[DocumentName, ...] = get_args(DocumentName)


@dataclass(frozen=True)
class Document:
    name: DocumentName
    file: str
    exists: bool
    fingerprint: str | None
    text: str  # with `\n` line endings, as a text field holds it
    error: str | None = None


@dataclass(frozen=True)
class Edit:
    """A new text for a document that was loaded with `expected`."""

    name: DocumentName
    text: str
    expected: str | None


def path_of(project: Path, name: DocumentName) -> Path:
    folder = ProjectFolder(project)
    return folder.requirements_md if name == "requirements" else folder.instructions_md


def _unix(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def load(project: Path, name: DocumentName) -> Document:
    path = path_of(project, name)
    try:
        content = read_bytes(path)
        text = "" if content is None else _unix(content.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, HarnessError) as exc:
        return Document(name, path.name, True, None, "", f"{path.name} cannot be read: {exc}")
    return Document(name, path.name, content is not None, fingerprint(content), text)


def new_content(project: Path, edit: Edit) -> bytes | None:
    """The bytes to write, in the file's line endings, or `None` when the text
    is not changed. Raises `EditConflict` if the file is not as it was loaded."""
    path = path_of(project, edit.name)
    old = read_bytes(path)
    if fingerprint(old) != edit.expected:
        raise EditConflict(f"{path} was changed elsewhere; nothing was saved")
    text = _unix(edit.text)
    if old is None:
        return text.encode("utf-8") if text else None
    try:
        before = old.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarnessError(f"{path.name} is not UTF-8 text; edit it by hand") from exc
    mark = "\ufeff" if before.startswith("\ufeff") else ""
    if text == _unix(before.removeprefix("\ufeff")):
        return None
    if "\r\n" in before:
        text = text.replace("\n", "\r\n")
    return (mark + text).encode("utf-8")


def diff(project: Path, edit: Edit) -> str:
    """What saving the text would change; empty when nothing."""
    path = path_of(project, edit.name)
    content = new_content(project, edit)
    if content is None:
        return ""
    old = read_bytes(path)
    before = "" if old is None else _unix(old.decode("utf-8-sig"))
    return diff_text(path.name, before, _unix(content.decode("utf-8-sig")))


def starts_new_increment(project: Path, edit: Edit) -> bool:
    """Whether the next run would archive the spec because of this save."""
    if edit.name != "requirements":
        return False
    content = new_content(project, edit)
    current = read_increment(ProjectFolder(project)) if content is not None else None
    if content is None or current is None:
        return False
    # hashed as the run reads it (orchestrator `_ensure_increment`)
    digest = hashlib.sha256(_unix(content.decode("utf-8")).encode("utf-8")).hexdigest()
    return digest != current.requirements_sha256
