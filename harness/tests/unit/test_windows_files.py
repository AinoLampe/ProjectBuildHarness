"""PBH-61: what Windows file systems do that others do not, for the harness
files an implementer call must not change (PBH-54) and for session worktrees."""

import errno
import os
import stat
import sys
from pathlib import Path

import pytest

from harness.protected import Protected
from harness.workspace import Workspace

windows = pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")


def _junction(link: Path, target: Path) -> None:
    """A directory junction, which anyone may create (`mklink /J`)."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


def _project(tmp_path: Path) -> tuple[Path, Path, Path]:
    root, outside = tmp_path / "project", tmp_path / "outside"
    (root / "journal").mkdir(parents=True)
    (root / "spec").mkdir()
    (root / "journal" / "progress.json").write_text("[]", encoding="utf-8")
    outside.mkdir()
    (outside / "mine.txt").write_text("keep me", encoding="utf-8")
    return root, outside, root / "journal" / "reverted" / "unit"


@windows
@pytest.mark.parametrize("name", ["journal/link", "journal", "spec"])
def test_a_junction_made_by_a_call_moves_nothing_outside(tmp_path: Path, name: str) -> None:
    root, outside, keep = _project(tmp_path)
    (outside / "concept.md").write_text("mine", encoding="utf-8")
    before = Protected.take(root)
    if name != "journal/link":
        (root / name).rename(tmp_path / "put-aside")
    _junction(root / name, outside)

    changed = before.restore(keep)

    assert (outside / "mine.txt").read_text(encoding="utf-8") == "keep me"
    assert (outside / "concept.md").read_text(encoding="utf-8") == "mine"
    assert changed and not os.path.isjunction(root / name)
    assert (root / "journal" / "progress.json").read_text(encoding="utf-8") == "[]"


@windows
def test_a_junction_that_was_there_before_is_left_and_put_back(tmp_path: Path) -> None:
    root, outside, keep = _project(tmp_path)
    _junction(root / "journal" / "shared", outside)
    before = Protected.take(root)
    assert before.restore(keep) == []
    os.rmdir(root / "journal" / "shared")

    assert before.restore(keep) == ["journal/shared"]

    assert os.path.isjunction(root / "journal" / "shared")
    assert (outside / "mine.txt").read_text(encoding="utf-8") == "keep me"


def test_a_read_only_file_is_restored_from_another_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Across drives a move copies and then deletes, which Windows refuses for
    a read-only file."""
    root, _, keep = _project(tmp_path)
    before = Protected.take(root)
    changed_file = root / "journal" / "progress.json"
    changed_file.write_text("tampered", encoding="utf-8")
    changed_file.chmod(stat.S_IREAD)

    def other_drive(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", other_drive)

    assert before.restore(keep) == ["journal/progress.json"]

    assert changed_file.read_text(encoding="utf-8") == "[]"


def test_a_file_renamed_only_in_case_is_not_lost(tmp_path: Path) -> None:
    root, _, keep = _project(tmp_path)
    (root / "journal" / "T-001").mkdir()
    (root / "journal" / "T-001" / "round.json").write_text("{}", encoding="utf-8")
    before = Protected.take(root)
    (root / "journal" / "T-001").rename(root / "journal" / "t-001")

    before.restore(keep)

    assert (root / "journal" / "T-001" / "round.json").read_text(encoding="utf-8") == "{}"


@windows
def test_removing_a_session_leaves_what_a_junction_in_it_points_to(tmp_path: Path) -> None:
    root, outside, _ = _project(tmp_path)
    workspace = Workspace(root)
    workspace.ensure_repo()
    session = workspace.create_session("T-001")
    _junction(session.path / "out", outside)

    workspace.remove_session(session)

    assert (outside / "mine.txt").read_text(encoding="utf-8") == "keep me"


@pytest.mark.parametrize("name", ["journal/progress.json", "spec/concept.md"])
def test_a_file_replaced_by_a_directory_holding_the_same_name_is_restored(
    tmp_path: Path, name: str
) -> None:
    root, _, keep = _project(tmp_path)
    (root / name).write_text("original", encoding="utf-8")
    before = Protected.take(root)
    (root / name).unlink()
    (root / name).mkdir()
    (root / name / Path(name).name).write_text("inner", encoding="utf-8")

    changed = before.restore(keep)

    assert (root / name).read_text(encoding="utf-8") == "original", changed
    copies = [p for p in keep.rglob(Path(name).name) if p.is_file()]
    assert [p.read_text(encoding="utf-8") for p in copies] == ["inner"]
