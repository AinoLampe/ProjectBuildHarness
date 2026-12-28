"""The project lock where the usual place cannot be used (PBH-31)."""

import os
import tempfile
import threading
from pathlib import Path

import pytest

from harness.lock import active_run, lock_path, project_lock


def test_the_lock_moves_when_the_folder_above_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    real = os.access

    def access(path: Path, mode: int) -> bool:
        return Path(path) != tmp_path and real(path, mode)

    monkeypatch.setattr(os, "access", access)

    assert lock_path(root).parent == Path(tempfile.gettempdir())
    with project_lock(root, "test"):
        assert active_run(root) is not None
    assert active_run(root) is None


def test_probing_at_the_same_time_finds_no_run(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    with project_lock(root, "earlier"):
        pass
    found: list[str] = []

    def probe() -> None:
        found.extend(filter(None, (active_run(root) for _ in range(500))))

    threads = [threading.Thread(target=probe) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert found == []
