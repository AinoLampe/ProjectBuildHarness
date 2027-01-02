"""The harness's own files, which an implementer call must not change
(PBH-54): the spec, the journal, the config and the user's input files. A
change is undone, what the call left there is kept in another directory, and
the caller turns the returned names into a review finding. While a call runs,
the state is also kept beside the project, for the next run to compare with if
the harness is killed (PBH-70)."""

import base64
import contextlib
import json
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from harness.core.names import numbered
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
    junctions: frozenset[str]  # those of `links` that are Windows junctions
    unreadable: frozenset[str]
    identity: tuple[int, int]  # of the root directory itself
    dirs: tuple[str, ...] = _DIRS

    @staticmethod
    def take(root: Path, allowed: Path | None = None, dirs: tuple[str, ...] = _DIRS) -> "Protected":
        paths, links = _walk(root, allowed, dirs)
        contents = {name: _read(root / name) for name in paths}
        return Protected(
            root,
            allowed,
            {name: data for name, data in contents.items() if data is not None},
            {name: os.readlink(root / name) for name in links},
            frozenset(name for name in links if os.path.isjunction(root / name)),
            frozenset(name for name, data in contents.items() if data is None),
            _identity(root),
            dirs,
        )

    def persist(self, record: Path) -> None:
        """Write this state to `record`, all or nothing."""
        allowed = self.allowed
        data = {
            "allowed": None if allowed is None else allowed.relative_to(self.root).as_posix(),
            "dirs": list(self.dirs),
            "files": {n: base64.b64encode(d).decode("ascii") for n, d in self.files.items()},
            "links": self.links,
            "unreadable": sorted(self.unreadable),
        }
        record.parent.mkdir(parents=True, exist_ok=True)
        temporary = record.with_suffix(".tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temporary, record)

    @staticmethod
    def load(root: Path, record: Path) -> "Protected":
        """Raises `ValueError` for a record that is broken or names anything
        but the harness files of `root`."""
        data = json.loads(record.read_text(encoding="utf-8"))
        allowed = data["allowed"]
        dirs = tuple(data["dirs"])
        names = [*data["files"], *data["links"], *data["unreadable"]]
        if set(dirs) - set(_DIRS) or not all(_is_protected_name(n, dirs) for n in names):
            raise ValueError("it names files that are not the harness's")
        return Protected(
            root,
            None if allowed is None else root / allowed,
            {n: base64.b64decode(d) for n, d in data["files"].items()},
            data["links"],
            frozenset(),
            frozenset(data["unreadable"]),
            _identity(root),
            dirs,
        )

    def differences(self) -> list[str]:
        """The protected names that are not as this state has them."""
        now = Protected.take(self.root, self.allowed, self.dirs)
        names = {*self.files, *self.links, *now.files, *now.links}
        found: list[str] = []
        for name in sorted(names - self.unreadable - now.unreadable):
            before, after = self.files.get(name), now.files.get(name)
            if self.links.get(name) != now.links.get(name):
                found.append(name)
            elif before == after:
                continue
            # the log only grows
            elif name != _APPEND_ONLY or after is None or not after.startswith(before or b""):
                found.append(name)
        return found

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
            for top in self.dirs:
                _open_up(self.root / top)
            paths, links = _walk(self.root, self.allowed, self.dirs)
            names = {*paths, *links, *self.files, *self.links}
            # What the call added goes first: where names ignore case, a renamed
            # file would otherwise be moved away after it was restored. Among
            # each, outer paths first: what stands in the way goes before what
            # lies below.
            known = {*self.files, *self.links}
            for name in sorted(names - self.unreadable, key=lambda n: (n in known, n)):
                try:
                    if self._restore_one(name, staging):
                        changed.append(name)
                except OSError as exc:
                    changed.append(f"{name} (could not be restored: {exc.strerror})")
        except OSError as exc:
            changed.append(f"{self.root} (could not be checked: {exc.strerror})")
        changed.sort()  # by name, not by the order they were restored in
        if note := self._file_away(staging, keep):
            changed.append(note)
        # a file name need not be valid UTF-8; the journal is
        return [name.encode("utf-8", "backslashreplace").decode("utf-8") for name in changed]

    def _restore_one(self, name: str, staging: Path) -> bool:
        path = self.root / name
        linked = is_link(path)
        if name in self.links:
            junction = name in self.junctions
            if (
                linked
                and os.path.isjunction(path) == junction
                and os.readlink(path) == self.links[name]
            ):
                return False
            self._clear(path, staging)
            if junction:
                _make_junction(path, self.links[name])
            else:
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
            if is_link(current):
                name = current.relative_to(self.root).as_posix()
                if not last and self.links.get(name) == os.readlink(current):
                    raise OSError(0, "it lies behind a link")
                current.unlink()
            elif current.exists() and (last or current.is_file()):
                target = staging.joinpath(*parts[: index + 1])
                target.parent.mkdir(parents=True, exist_ok=True)
                # something below it may have been moved there already
                target = next(
                    free
                    for free in map(target.with_name, numbered(part))
                    if not os.path.lexists(free)
                )
                _make_deletable(current)
                shutil.move(current, target)
        path.parent.mkdir(parents=True, exist_ok=True)

    def _file_away(self, staging: Path, keep: Path) -> str | None:
        """Move the gathered copies to `keep`; if that is not safe, say where
        they stay."""
        if not any(staging.iterdir()):
            staging.rmdir()
            return None
        try:
            target = next(
                free
                for free in map(keep.with_name, numbered(keep.name))
                if not os.path.lexists(free)
            )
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


def guard_dir(root: Path) -> Path:
    """Where the state from before a call is kept while it runs: beside the
    project, not in the directory the call works in."""
    root = root.resolve()  # `.` has no name, and would put it inside
    return root.parent / f".{root.name}-harness-guard"


def check_interrupted(root: Path, stamp: str) -> str | None:
    """Compare the project with what it was before the calls of a run that was
    killed. Returns what to tell the user, once; nothing is changed, because
    the user may have edited files since. The earlier versions are saved in
    `journal/reverted/`."""
    records = sorted(guard_dir(root).glob("*.json"))
    if not records:
        return None
    keep = root / _KEPT / f"interrupted-{stamp}"
    # a link left there could lead anywhere
    if any(is_link(p) for p in (root / "journal", root / _KEPT, keep)):
        keep = guard_dir(root) / f"interrupted-{stamp}"
    changed: set[str] = set()
    broken: list[str] = []
    for record in records:
        try:
            before = Protected.load(root, record)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            record.rename(record.with_suffix(".broken"))
            broken.append(f"{record.with_suffix('.broken')} cannot be read ({exc})")
            continue
        for name in before.differences():
            changed.add(name)
            if name in before.files:
                target = keep / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(before.files[name])
        record.unlink()
    said = "the last run was stopped during a call"
    if broken:
        said += f"; {'; '.join(broken)}, so check the harness files yourself"
    if changed:
        said += (
            ", and these harness files are not as they were before it: "
            f"{', '.join(sorted(changed))}. The call may have changed them, or you have "
            f"since. The earlier versions are in {keep}: restore what you did not change "
            "yourself, then run again"
        )
    return said if changed or broken else None


def _is_protected_name(name: str, dirs: tuple[str, ...]) -> bool:
    parts = name.split("/")
    if "\\" in name or ":" in parts[0] or any(p in ("", ".", "..") for p in parts):
        return False
    return parts[0] in dirs or name in _FILES


def is_link(path: Path) -> bool:
    """A symbolic link or a Windows junction. A junction needs no privilege to
    create, and `is_symlink()` does not report it."""
    return path.is_symlink() or os.path.isjunction(path)


def real_files(directory: Path) -> list[Path]:
    """The files that are in `directory` itself or below it, sorted: nothing a
    link or junction there leads to, and none if `directory` is one."""
    if is_link(directory):
        return []
    found: list[Path] = []
    for current, subdirs, names in os.walk(directory):
        subdirs[:] = [d for d in subdirs if not is_link(Path(current) / d)]
        found += [Path(current) / n for n in names if not is_link(Path(current) / n)]
    return sorted(p for p in found if p.is_file())


def _make_junction(path: Path, target: str) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(target.removeprefix("\\\\?\\"), str(path))


def _make_deletable(path: Path) -> None:
    """Across drives a move copies and then deletes, and Windows does not
    delete a read-only file."""
    if sys.platform != "win32":
        return
    found = [path]
    for directory, subdirs, names in os.walk(path):
        subdirs[:] = [d for d in subdirs if not is_link(Path(directory) / d)]
        found += [Path(directory) / n for n in names]
    for item in found:
        # a hard link shares its attributes with a file that may lie outside
        if item.is_file() and not is_link(item) and item.stat().st_nlink == 1:
            with contextlib.suppress(OSError):
                item.chmod(item.stat().st_mode | stat.S_IWRITE)


def _identity(root: Path) -> tuple[int, int]:
    """What is at `root` itself, not what a link there leads to."""
    try:
        status = root.lstat()
    except OSError:
        return (0, 0)
    return (status.st_dev, status.st_ino)


def _open_up(top: Path) -> None:
    """Give the owner access again to directories the call closed."""
    if is_link(top) or not top.is_dir():
        return
    pending = [top]
    while pending:
        directory = pending.pop()
        try:
            directory.chmod(directory.stat().st_mode | 0o700)
            pending += [p for p in directory.iterdir() if p.is_dir() and not is_link(p)]
        except OSError:
            continue  # reported when a file below it cannot be restored


def _is_left_out(root: Path, path: Path, name: str, allowed: Path | None) -> bool:
    """Whether `path` is not one of the protected files; `name` is its POSIX path
    relative to `root`."""
    parts = name.split("/")
    if parts[0] == "spec" and len(parts) > 1 and not is_harness_spec_entry(parts[1]):
        return True  # the project's own `spec/` files (PBH-67)
    if name == _KEPT and path.is_dir() and not is_link(path):
        return True
    if name.startswith(f"{_KEPT}/"):
        return True
    return allowed is not None and (path == allowed or allowed in path.parents)


def _entries_below(root: Path, base: Path) -> Iterator[Path]:
    """The files below `base` and the links among them. A link is not followed,
    and the kept copies of reverted files are skipped."""
    for directory, subdirs, names in os.walk(base):
        for entry in list(subdirs):
            child = Path(directory) / entry
            if is_link(child):
                yield child
                subdirs.remove(entry)  # `os.walk` would go into a junction
            elif child.relative_to(root).as_posix() == _KEPT:
                subdirs.remove(entry)
        for entry in names:
            yield Path(directory) / entry


def _walk(
    root: Path, allowed: Path | None, dirs: tuple[str, ...] = _DIRS
) -> tuple[list[str], list[str]]:
    """The protected files under `root` and the symbolic links among or above
    them, as POSIX paths relative to it."""
    files: list[str] = []
    links: list[str] = []

    def add(path: Path) -> None:
        name = path.relative_to(root).as_posix()
        if not _is_left_out(root, path, name, allowed):
            (links if is_link(path) else files).append(name)

    for top in dirs:
        base = root / top
        if is_link(base) or base.is_file():
            add(base)
            continue
        for path in _entries_below(root, base):
            add(path)
    for name in _FILES:
        if is_link(root / name) or (root / name).is_file():
            add(root / name)
    return files, links


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None
