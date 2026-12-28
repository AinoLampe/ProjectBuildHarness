"""The project lock where the usual place cannot be used (PBH-31)."""

import errno
import os
import stat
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


@pytest.mark.skipif(sys.platform == "win32", reason="Windows never locks a folder")
def test_where_a_folder_cannot_be_locked_the_file_beside_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    root = tmp_path / "project"
    root.mkdir()
    real = fcntl.flock

    def like_nfs(handle: int, operation: int) -> None:
        if stat.S_ISDIR(os.fstat(handle).st_mode):
            raise OSError(errno.EBADF, "Bad file descriptor")
        real(handle, operation)

    monkeypatch.setattr(fcntl, "flock", like_nfs)

    assert active_run(root) is None
    with project_lock(root, "first"):
        assert (active_run(root) or "").startswith("first")
        with pytest.raises(ProjectBusy), project_lock(root, "second"):
            pass
    assert active_run(root) is None

    def no_locks(handle: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    assert active_run(root) is None
    with pytest.raises(LockFailed, match="No locks"), project_lock(root, "third"):
        pass
