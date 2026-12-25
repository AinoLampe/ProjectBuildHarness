"""The harness's own files, which an implementer call must not change
(PBH-54): the spec, the journal, the config and the user's input files. A
change is undone, what the call left there is kept beside the journal, and
the caller turns the returned names into a review finding."""

import os
from dataclasses import dataclass
from pathlib import Path

_DIRS = ("spec", "journal")
_FILES = ("harness.config.yaml", "requirements.md", "instructions.md")
# written by the harness itself while a call runs
_LIVE = "journal/run.log"
_KEPT = "journal/reverted"


@dataclass(frozen=True)
class Protected:
    root: Path
    allowed: Path | None  # the directory this unit is meant to write
    files: dict[str, bytes]
    links: frozenset[str]

    @staticmethod
    def take(root: Path, allowed: Path | None = None) -> "Protected":
        paths, links = _walk(root, allowed)
        files = {name: data for name in paths if (data := _read(root / name)) is not None}
        return Protected(root, allowed, files, links)

    def restore(self, keep_as: str) -> list[str]:
        """Undo every change since `take`; returns the changed names. What the
        call left is saved under `journal/reverted/<keep_as>/`."""
        paths, links = _walk(self.root, self.allowed)
        changed: set[str] = set()
        for name in links - self.links:  # never write through a new link
            (self.root / name).unlink(missing_ok=True)
            changed.add(name)
        current = {name: _read(self.root / name) for name in paths if name not in links}
        for name in sorted(current.keys() | self.files.keys()):
            now, before = current.get(name), self.files.get(name)
            if now == before:
                continue
            changed.add(name)
            path = self.root / name
            if now is not None:
                _write(self.root / _KEPT / keep_as / name, now)
            if before is None:
                path.unlink(missing_ok=True)
            else:
                _write(path, before)
        return sorted(changed)


def _walk(root: Path, allowed: Path | None) -> tuple[list[str], frozenset[str]]:
    """The protected files under `root` and the symbolic links among or above
    them, as POSIX paths relative to it."""
    files: list[str] = []
    links: set[str] = set()

    def add(path: Path) -> None:
        name = path.relative_to(root).as_posix()
        if name in (_LIVE, _KEPT) or name.startswith(f"{_KEPT}/"):
            return
        if allowed is not None and (path == allowed or allowed in path.parents):
            return
        if path.is_symlink():
            links.add(name)
        else:
            files.append(name)

    for top in _DIRS:
        if (root / top).is_symlink():
            add(root / top)
            continue
        for directory, subdirs, names in os.walk(root / top):
            for entry in [d for d in subdirs if (Path(directory) / d).is_symlink()]:
                add(Path(directory) / entry)
            for entry in names:
                add(Path(directory) / entry)
    for name in _FILES:
        if (root / name).is_symlink() or (root / name).is_file():
            add(root / name)
    return files, frozenset(links)


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_bytes(data)
