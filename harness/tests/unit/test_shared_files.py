"""Windows refuses to replace a file while it is read, and the other way round:
a UI run failed on it."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness import shared_files
from harness.folder import ProjectFolder


def _busy(times: int, call: Callable[..., Any]) -> Callable[..., Any]:
    """`call`, refused `times` times first, as for a file somebody holds open."""
    left = [times]

    def refused_first(*args: Any, **kwargs: Any) -> Any:
        if left[0]:
            left[0] -= 1
            raise PermissionError(13, "Access is denied")
        return call(*args, **kwargs)

    return refused_first


def test_an_atomic_write_waits_for_a_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, path = ProjectFolder(tmp_path), tmp_path / "state.json"
    folder.write_json_atomic(path, ["old"])
    monkeypatch.setattr(os, "replace", _busy(3, os.replace))

    folder.write_json_atomic(path, ["new"])

    assert folder.read_json(path) == ["new"]
    assert list(tmp_path.iterdir()) == [path]


def test_a_read_waits_for_a_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder, path = ProjectFolder(tmp_path), tmp_path / "state.json"
    folder.write_json_atomic(path, ["stage"])
    monkeypatch.setattr(Path, "read_text", _busy(3, Path.read_text))

    assert folder.read_json(path, required=False) == ["stage"]


def test_a_file_that_stays_refused_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared_files, "_WAIT_S", 0.05)
    monkeypatch.setattr(os, "replace", _busy(1_000_000, os.replace))

    with pytest.raises(PermissionError):
        ProjectFolder(tmp_path).write_json_atomic(tmp_path / "state.json", [])
