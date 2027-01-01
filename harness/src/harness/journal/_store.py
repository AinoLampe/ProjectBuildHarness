"""What the journal's modules share: the lock and how records and files are kept."""

import functools
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from harness.folder import ProjectFolder

BUILD_FILE = "build.json"

# Parallel implementation sessions write the journal concurrently (PBH-7).
# Every writer below is a read-modify-write (or a multi-file update), so they
# all take this one re-entrant lock: no lost or interleaved entries. It is
# process-wide on purpose — journal writers of different project folders
# never run at the same time in practice, and a single lock cannot deadlock.
_JOURNAL_LOCK = threading.RLock()


def serialised[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with _JOURNAL_LOCK:
            return function(*args, **kwargs)

    return wrapper


class RecordList[T: BaseModel]:
    """A list of records in a JSON file of the journal, optionally with a
    Markdown copy that grows by one block per record. Writers hold the journal
    lock (`serialised`)."""

    def __init__(
        self,
        model: type[T],
        json_path: Callable[[ProjectFolder], Path],
        *,
        md_path: Callable[[ProjectFolder], Path] | None = None,
        heading: str = "",
    ) -> None:
        self._model = model
        self._json_path = json_path
        self._md_path = md_path
        self._heading = heading

    def read(self, folder: ProjectFolder) -> list[T]:
        raw = folder.read_json(self._json_path(folder), required=False)
        if not raw:
            return []
        return [self._model.model_validate(item) for item in raw]

    def write(self, folder: ProjectFolder, records: list[T]) -> None:
        folder.write_json_atomic(
            self._json_path(folder), [r.model_dump(mode="json") for r in records]
        )

    def append(self, folder: ProjectFolder, record: T, *, block: str | None = None) -> None:
        """Add `record`; `block` is its text in the Markdown copy."""
        records = self.read(folder)
        records.append(record)
        self.write(folder, records)
        if block is None or self._md_path is None:
            return
        path = self._md_path(folder)
        if not path.exists():
            folder.append_text(path, f"# {self._heading}\n\n")
        folder.append_text(path, block)


class UnitFile:
    """A small file in a unit's journal folder."""

    def __init__(self, name: str) -> None:
        self._name = name

    def path(self, folder: ProjectFolder, unit_id: str) -> Path:
        return folder.journal_unit_dir(unit_id) / self._name

    def read(self, folder: ProjectFolder, unit_id: str) -> Any:
        """Its JSON content, `None` when there is none."""
        return folder.read_json(self.path(folder, unit_id), required=False)

    def write(self, folder: ProjectFolder, unit_id: str, content: Any) -> None:
        folder.write_json_atomic(self.path(folder, unit_id), content)

    def clear(self, folder: ProjectFolder, unit_id: str) -> None:
        self.path(folder, unit_id).unlink(missing_ok=True)


def build_record(folder: ProjectFolder) -> dict[str, object]:
    """`journal/build.json`, written by `completion`; empty without one."""
    raw = folder.read_json(folder.journal_dir / BUILD_FILE, required=False)
    return cast("dict[str, object]", raw) if raw else {}
