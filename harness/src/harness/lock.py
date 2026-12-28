"""One run per project at a time (PBH-31).

The lock is an operating-system file lock beside the project, so it is gone
with its process, also after a crash or a kill: nothing stale has to be
cleaned up. The file itself stays and says who last held it.
"""

import contextlib
import os
import sys
import time
from collections.abc import Generator
from pathlib import Path

from harness.core.errors import HarnessError

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

# Windows locks bytes, and nobody may read a locked byte: one far behind the text
_LOCKED_BYTE = 1 << 30
# `active_run` holds the lock for a moment; a starting run waits that out
_RETRY_S = 1.0


class ProjectBusy(HarnessError):
    """Another run is working on the project."""


def lock_path(root: Path) -> Path:
    root = root.resolve()
    return root.parent / f".{root.name}-harness.lock"


def _try_lock(handle: int) -> bool:
    try:
        if sys.platform == "win32":
            os.lseek(handle, _LOCKED_BYTE, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle: int) -> None:
    if sys.platform == "win32":
        os.lseek(handle, _LOCKED_BYTE, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


def _holder(handle: int) -> str:
    os.lseek(handle, 0, os.SEEK_SET)
    text = os.read(handle, 200).decode("utf-8", errors="replace").strip()
    return text or "another process"


@contextlib.contextmanager
def project_lock(root: Path, holder: str) -> Generator[None]:
    """Hold the project's lock, or raise `ProjectBusy`."""
    handle = os.open(lock_path(root), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + _RETRY_S
        while not _try_lock(handle):
            if time.monotonic() > deadline:
                raise ProjectBusy(
                    f"another run is working on this project ({_holder(handle)}); "
                    "wait for it to end or stop it"
                )
            time.sleep(0.05)
        os.lseek(handle, 0, os.SEEK_SET)
        os.ftruncate(handle, 0)
        os.write(handle, f"{holder}, process {os.getpid()}".encode())
        try:
            yield
        finally:
            _unlock(handle)
    finally:
        os.close(handle)


def active_run(root: Path) -> str | None:
    """Who is running on the project now, or `None`."""
    try:
        handle = os.open(lock_path(root), os.O_RDWR)
    except OSError:
        return None
    try:
        if _try_lock(handle):
            _unlock(handle)
            return None
        return _holder(handle)
    finally:
        os.close(handle)
