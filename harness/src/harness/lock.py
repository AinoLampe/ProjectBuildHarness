"""One run per project at a time (PBH-31).

The lock is an operating-system file lock, so it is gone with its process, also
after a crash or a kill: nothing stale has to be cleaned up. On Linux and macOS
the project folder itself is locked: whoever can use it finds the same lock.
Windows cannot lock a folder; there a file beside the project is locked. That
file also says who last held the lock, and stays.
"""

import contextlib
import errno
import os
import sys
import threading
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
# what a lock that another process holds answers with, per system
_HELD = (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK)
# `active_run` holds the lock for a moment; a starting run waits that out
_RETRY_S = 1.0
# two probes of this process must not take each other for a run
_probing = threading.RLock()


class ProjectBusy(HarnessError):
    """Another run is working on the project."""


class LockFailed(HarnessError):
    """The lock cannot be taken at all, so no run can be started."""


def lock_path(root: Path) -> Path:
    """The file beside the project that says who holds the lock."""
    root = root.resolve()
    return root.parent / f".{root.name}-harness.lock"


def _try_lock(handle: int) -> bool:
    """Whether the lock is taken now; `False` if another holds it. Any other
    failure is raised: it does not mean that a run is active."""
    try:
        if sys.platform == "win32":
            os.lseek(handle, _LOCKED_BYTE, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in _HELD:
            return False
        raise
    return True


def _locked(handle: int) -> bool:
    with _probing:
        return _try_lock(handle)


def _open_and_try(root: Path, *, create: bool) -> tuple[int, bool, bool]:
    """A descriptor to lock, whether it is locked now, and whether it is the
    file beside the project."""
    if sys.platform != "win32":
        handle = os.open(root, os.O_RDONLY)
        try:
            return handle, _locked(handle), False
        except OSError:
            # NFS locks only what is open for writing, which a folder cannot be
            os.close(handle)
    handle = os.open(lock_path(root), os.O_RDWR | (os.O_CREAT if create else 0), 0o600)
    try:
        return handle, _locked(handle), True
    except OSError:
        os.close(handle)
        raise


def _unlock(handle: int) -> None:
    if sys.platform == "win32":
        os.lseek(handle, _LOCKED_BYTE, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


def _holder(root: Path) -> str:
    try:
        with lock_path(root).open("rb") as file:
            text = file.read(200).decode("utf-8", errors="replace").strip()
    except OSError:
        text = ""
    return text or "another process"


def _write(handle: int, holder: str) -> None:
    os.lseek(handle, 0, os.SEEK_SET)
    os.ftruncate(handle, 0)
    os.write(handle, f"{holder}, process {os.getpid()}".encode())


def _say_who(root: Path, holder: str) -> None:
    """Only information: a folder above that cannot be written does not matter."""
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        handle = os.open(lock_path(root), flags, 0o600)
    except OSError:
        return
    try:
        _write(handle, holder)
    finally:
        os.close(handle)


@contextlib.contextmanager
def project_lock(root: Path, holder: str) -> Generator[None]:
    """Hold the project's lock, or raise `ProjectBusy`."""
    try:
        handle, locked, is_file = _open_and_try(root, create=True)
    except OSError as error:
        raise LockFailed(f"the project cannot be locked: {error}") from error
    try:
        deadline = time.monotonic() + _RETRY_S
        while not (locked or _locked(handle)):
            if time.monotonic() > deadline:
                raise ProjectBusy(
                    f"another run is working on this project ({_holder(root)}); "
                    "wait for it to end or stop it"
                )
            time.sleep(0.05)
        # not through a second descriptor: closing it would drop a lock on NFS
        if is_file:
            _write(handle, holder)
        else:
            _say_who(root, holder)
        try:
            yield
        finally:
            _unlock(handle)
    finally:
        os.close(handle)


def active_run(root: Path) -> str | None:
    """Who is running on the project now, or `None`."""
    with _probing:  # until it is unlocked again
        try:
            handle, locked, _ = _open_and_try(root, create=False)
        except OSError:
            return None
        try:
            if locked:
                _unlock(handle)
                return None
        finally:
            os.close(handle)
    return _holder(root)
