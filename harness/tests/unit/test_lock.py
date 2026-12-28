"""The project lock where the usual place cannot be used (PBH-31)."""

import os
import sys
import threading
from pathlib import Path

import pytest

from harness.lock import LockFailed, ProjectBusy, active_run, lock_path, project_lock


@pytest.mark.skipif(sys.platform == "win32", reason="Windows locks the file beside it")
def test_who_cannot_write_beside_the_project_finds_the_same_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    real = os.open

    def refused(path: str, flags: int, mode: int = 0o777) -> int:
        if Path(path) == lock_path(root):
            raise PermissionError(13, "Permission denied")
        return real(path, flags, mode)

    with project_lock(root, "first"):
        monkeypatch.setattr(os, "open", refused)
        assert active_run(root) is not None
        with pytest.raises(ProjectBusy), project_lock(root, "second"):
            pass
    with project_lock(root, "second"):
        assert active_run(root) is not None
    assert active_run(root) is None


def test_a_project_that_cannot_be_locked_is_refused_with_the_reason(tmp_path: Path) -> None:
    missing = tmp_path / "gone" / "project"

    with pytest.raises(LockFailed, match="cannot be locked"), project_lock(missing, "test"):
        pass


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
