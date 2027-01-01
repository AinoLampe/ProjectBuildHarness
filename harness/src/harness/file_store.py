"""Safe writing of the files a user edits through the UI (PBH-21, PBH-27):
atomic, and never over a change made since the file was read."""

import difflib
import os
import stat
import uuid
from pathlib import Path

from harness import shared_files
from harness.core.errors import HarnessError
from harness.core.hashing import sha256_bytes


class EditConflict(HarnessError):  # reads as what happened
    """The file changed on disk after it was loaded; nothing was written."""


def read_bytes(path: Path) -> bytes | None:
    """The content of `path`, or `None` when there is no such file."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HarnessError(f"could not read {path}: {exc}") from exc


def fingerprint(content: bytes | None) -> str | None:
    return None if content is None else sha256_bytes(content)


def unified(before: str, after: str, before_name: str, after_name: str) -> str:
    """The unified diff of two texts, line ends not counted."""
    lines = difflib.unified_diff(
        before.splitlines(), after.splitlines(), before_name, after_name, lineterm=""
    )
    return "\n".join(lines)


def diff_text(name: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(), new.splitlines(), f"{name} (on disk)", f"{name} (after saving)", n=3
    )
    return "".join(f"{line.rstrip()}\n" for line in lines)


def write_unchanged_since(path: Path, content: bytes, expected: str | None) -> None:
    """Write `content` atomically if `path` still has the fingerprint
    `expected` (`None`: it does not exist yet)."""
    conflict = EditConflict(f"{path} was changed on disk since it was loaded; nothing was written")
    if fingerprint(read_bytes(path)) != expected:
        raise conflict
    # a symlinked file stays a link: its target is replaced
    target = path.resolve()
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_bytes(content)
        if expected is None:
            _create(temp, target, content)
        else:
            os.chmod(temp, stat.S_IMODE(target.stat().st_mode))
            shared_files.replace(temp, target)
    except FileExistsError:
        raise conflict from None
    except OSError as exc:
        raise HarnessError(f"could not write {path}: {exc}") from exc
    finally:
        temp.unlink(missing_ok=True)


def _create(temp: Path, target: Path, content: bytes) -> None:
    """Put a new file in place; `FileExistsError` if one appeared meanwhile."""
    try:
        os.link(temp, target)
    except FileExistsError:
        raise
    except OSError:  # a file system without hard links
        with target.open("xb") as handle:
            handle.write(content)
