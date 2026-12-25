"""The harness's own files, which an implementer call must not change
(PBH-54): the spec, the journal, the config and the user's input files. A
change is undone, what the call left there is kept in another directory, and
the caller turns the returned names into a review finding."""

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from harness.tree import is_harness_spec_entry

_DIRS = ("spec", "journal")
_FILES = ("harness.config.yaml", "requirements.md", "instructions.md")
# the harness appends to it while a call runs: it may only grow
_APPEND_ONLY = "journal/run.log"
_KEPT = "journal/reverted"


@dataclass(frozen=True)
class Protected:
    root: Path
    allowed: Path | None  # the directory this unit is meant to write
    files: dict[str, bytes]
    links: dict[str, str]  # name -> target
    unreadable: frozenset[str]
    identity: tuple[int, int]  # of the root directory itself

    @staticmethod
    def take(root: Path, allowed: Path | None = None) -> "Protected":
        paths, links = _walk(root, allowed)
        contents = {name: _read(root / name) for name in paths}
        return Protected(
            root,
            allowed,
            {name: data for name, data in contents.items() if data is not None},
            {name: os.readlink(root / name) for name in links},
            frozenset(name for name, data in contents.items() if data is None),
            _identity(root),
        )

    def restore(self, keep: Path) -> list[str]:
        """Undo every change since `take`; returns the changed names. What the
        call left is saved under `keep` (or `keep-2`, ...). Never raises for a
        file it cannot restore: it says so in the returned names. No file or
        directory with content is deleted, and nothing outside `root` or
        behind a link is moved."""
        if _identity(self.root) != self.identity:
            # everything below would now be someone else's
            return [f"{self.root} was replaced during the call; nothing in it was restored"]
        # gathered outside the project, so that restoring cannot disturb it
        staging = Path(tempfile.mkdtemp(prefix="harness-reverted-"))
        changed: list[str] = []
        try:
            for top in _DIRS:
                _open_up(self.root / top)
            paths, links = _walk(self.root, self.allowed)
            names = {*paths, *links, *self.files, *self.links}
            # outer paths first: what stands in the way goes before what lies below
            for name in sorted(names - self.unreadable):
                try:
                    if self._restore_one(name, staging):
                        changed.append(name)
                except OSError as exc:
                    changed.append(f"{name} (could not be restored: {exc.strerror})")
        except OSError as exc:
            changed.append(f"{self.root} (could not be checked: {exc.strerror})")
        if note := self._file_away(staging, keep):
            changed.append(note)
        # a file name need not be valid UTF-8; the journal is
        return [name.encode("utf-8", "backslashreplace").decode("utf-8") for name in changed]

    def _restore_one(self, name: str, staging: Path) -> bool:
        path = self.root / name
        linked = path.is_symlink()
        if name in self.links:
            if linked and os.readlink(path) == self.links[name]:
                return False
            self._clear(path, staging)
            path.symlink_to(self.links[name])
            return True
        before = self.files.get(name)
        now = _read(path) if not linked and path.is_file() else None
        if before is None:
            if not os.path.lexists(path) or name == _APPEND_ONLY and not linked:
                return False
            self._clear(path, staging)
            return True
        if now == before or (name == _APPEND_ONLY and now is not None and now.startswith(before)):
            return False
        if name == _APPEND_ONLY and now is not None:
            old = set(before.splitlines(keepends=True))
            before += b"".join(x for x in now.splitlines(keepends=True) if x not in old)
        self._clear(path, staging)
        path.write_bytes(before)
        return True

    def _clear(self, path: Path, staging: Path) -> None:
        """Make room for `path`: move whatever is there, or stands where one of
        its directories belongs, into `staging`. A new link is only removed."""
        current = self.root
        parts = path.relative_to(self.root).parts
        for index, part in enumerate(parts):
            current = current / part
            last = index == len(parts) - 1
            if current.is_symlink():
                name = current.relative_to(self.root).as_posix()
                if not last and self.links.get(name) == os.readlink(current):
                    raise OSError(0, "it lies behind a link")
                current.unlink()
            elif current.exists() and (last or current.is_file()):
                target = staging.joinpath(*parts[: index + 1])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(current, target)
        path.parent.mkdir(parents=True, exist_ok=True)

    def _file_away(self, staging: Path, keep: Path) -> str | None:
        """Move the gathered copies to `keep`; if that is not safe, say where
        they stay."""
        if not any(staging.iterdir()):
            staging.rmdir()
            return None
        try:
            number, target = 1, keep
            while os.path.lexists(target):
                number += 1
                target = keep.with_name(f"{keep.name}-{number}")
            # no link between the journal and the copies: it could lead anywhere
            journal = keep.parents[2]
            expected = journal.resolve() / target.relative_to(journal)
            if target.parent.resolve() != expected.parent:
                raise OSError(0, "its directory is a link")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(staging, target)
        except (OSError, ValueError, IndexError):
            return f"(copies of what the call wrote are in {staging})"
        return None


def _identity(root: Path) -> tuple[int, int]:
    """What is at `root` itself, not what a link there leads to."""
    try:
        status = root.lstat()
    except OSError:
        return (0, 0)
    return (status.st_dev, status.st_ino)


def _open_up(top: Path) -> None:
    """Give the owner access again to directories the call closed."""
    if top.is_symlink() or not top.is_dir():
        return
    pending = [top]
    while pending:
        directory = pending.pop()
        try:
            directory.chmod(directory.stat().st_mode | 0o700)
            pending += [p for p in directory.iterdir() if p.is_dir() and not p.is_symlink()]
        except OSError:
            continue  # reported when a file below it cannot be restored


def _walk(root: Path, allowed: Path | None) -> tuple[list[str], list[str]]:
    """The protected files under `root` and the symbolic links among or above
    them, as POSIX paths relative to it."""
    files: list[str] = []
    links: list[str] = []

    def add(path: Path) -> None:
        name = path.relative_to(root).as_posix()
        parts = name.split("/")
        if parts[0] == "spec" and len(parts) > 1 and not is_harness_spec_entry(parts[1]):
            return  # the project's own `spec/` files (PBH-67)
        if name == _KEPT and path.is_dir() and not path.is_symlink():
            return
        if name.startswith(f"{_KEPT}/"):
            return
        if allowed is not None and (path == allowed or allowed in path.parents):
            return
        (links if path.is_symlink() else files).append(name)

    for top in _DIRS:
        base = root / top
        if base.is_symlink() or base.is_file():
            add(base)
            continue
        for directory, subdirs, names in os.walk(base):
            for entry in list(subdirs):
                child = Path(directory) / entry
                if child.is_symlink():
                    add(child)
                elif child.relative_to(root).as_posix() == _KEPT:
                    subdirs.remove(entry)
            for entry in names:
                add(Path(directory) / entry)
    for name in _FILES:
        if (root / name).is_symlink() or (root / name).is_file():
            add(root / name)
    return files, links


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None
