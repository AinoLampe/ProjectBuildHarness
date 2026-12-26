"""PBH-54: deletions are reported, broken links do not end the run, and the
implementer cannot change the harness's own files."""

import os
import shutil
import sys
from pathlib import Path

import pytest

from harness.protected import Protected
from harness.stages.implement import diff_changed_paths, snapshot_tree
from harness.stages.review import render_changed_files


def test_a_deleted_file_is_reported_and_marked(tmp_path: Path) -> None:
    (tmp_path / "gone.py").write_text("x", encoding="utf-8")
    (tmp_path / "kept.py").write_text("x", encoding="utf-8")
    before = snapshot_tree(tmp_path)
    (tmp_path / "gone.py").unlink()

    changed = diff_changed_paths(before, snapshot_tree(tmp_path))

    assert changed == [tmp_path / "gone.py"]
    assert render_changed_files(changed) == f"{tmp_path / 'gone.py'} (deleted)"


def test_a_broken_link_and_a_vanishing_file_do_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "link").symlink_to(tmp_path / "nowhere")
    (tmp_path / "vanishing.py").write_text("x", encoding="utf-8")
    original = Path.lstat
    original_stat = Path.stat

    def gone(path: Path, *, follow_symlinks: bool = True) -> object:
        if path.name == "vanishing.py":
            raise FileNotFoundError(path)
        return original_stat(path, follow_symlinks=follow_symlinks)

    def gone_too(path: Path) -> object:
        if path.name == "vanishing.py":
            raise FileNotFoundError(path)
        return original(path)

    monkeypatch.setattr(Path, "stat", gone)
    monkeypatch.setattr(Path, "lstat", gone_too)

    assert list(snapshot_tree(tmp_path)) == [tmp_path / "link"]


def test_changes_to_the_harness_files_are_undone_and_kept(tmp_path: Path) -> None:
    for name in ("spec/tickets/010.md", "journal/progress.json", "harness.config.yaml"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("original", encoding="utf-8")
    pending = tmp_path / "spec" / "tickets" / "acceptance"
    pending.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("mine", encoding="utf-8")
    guard = Protected.take(tmp_path, allowed=pending)

    (tmp_path / "spec/tickets/010.md").write_text("easier", encoding="utf-8")
    (tmp_path / "journal/progress.json").unlink()
    (tmp_path / "journal/progress.json").symlink_to(outside)
    (tmp_path / "harness.config.yaml").unlink()
    (tmp_path / "spec/tickets/new.md").write_text("added", encoding="utf-8")
    (pending / "test_e2e.py").write_text("wanted", encoding="utf-8")
    (tmp_path / "journal/run.log").write_text("the harness's own", encoding="utf-8")

    keep = tmp_path / "journal" / "reverted" / "T-010" / "round-1"
    changed = guard.restore(keep)

    assert changed == [
        "harness.config.yaml",
        "journal/progress.json",
        "spec/tickets/010.md",
        "spec/tickets/new.md",
    ]
    for name in ("spec/tickets/010.md", "journal/progress.json", "harness.config.yaml"):
        assert (tmp_path / name).read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "spec/tickets/new.md").exists()
    assert outside.read_text(encoding="utf-8") == "mine"
    assert (pending / "test_e2e.py").exists() and (tmp_path / "journal/run.log").exists()
    kept = tmp_path / "journal/reverted/T-010/round-1/spec/tickets/010.md"
    assert kept.read_text(encoding="utf-8") == "easier"
    assert guard.restore(keep) == []


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "spec").mkdir(parents=True)
    (root / "journal").mkdir()
    for name in ("spec/concept.md", "journal/run.log", "requirements.md"):
        (root / name).write_text("original\n", encoding="utf-8")
    return root


def test_directories_and_files_swapped_by_the_agent_are_restored(tmp_path: Path) -> None:
    root = _project(tmp_path)
    guard = Protected.take(root)
    shutil.rmtree(root / "spec")
    (root / "spec").write_text("a file", encoding="utf-8")
    (root / "requirements.md").unlink()
    (root / "requirements.md" / "sub").mkdir(parents=True)

    changed = guard.restore(tmp_path / "journal" / "reverted" / "unit" / "round-1")

    assert changed == ["requirements.md", "spec", "spec/concept.md"]
    for name in ("spec/concept.md", "requirements.md"):
        assert (root / name).read_text(encoding="utf-8") == "original\n"
    assert (tmp_path / "journal/reverted/unit/round-1" / "spec").read_text(
        encoding="utf-8"
    ) == "a file"


def test_the_run_log_may_grow_but_not_shrink(tmp_path: Path) -> None:
    root = _project(tmp_path)
    guard = Protected.take(root)
    (root / "journal/run.log").write_text("original\nnext\n", encoding="utf-8")
    assert guard.restore(tmp_path / "journal" / "reverted" / "unit" / "round-1") == []

    (root / "journal/run.log").write_text("next\n", encoding="utf-8")

    assert guard.restore(tmp_path / "journal" / "reverted" / "unit" / "round-1") == [
        "journal/run.log"
    ]
    assert (root / "journal/run.log").read_text(encoding="utf-8") == "original\nnext\n"


def test_links_neither_lead_writes_outside_nor_get_lost(tmp_path: Path) -> None:
    root = _project(tmp_path)
    mine = tmp_path / "mine.md"
    mine.write_text("mine", encoding="utf-8")
    (root / "instructions.md").symlink_to(mine)
    outside = tmp_path / "outside"
    outside.mkdir()
    guard = Protected.take(root)
    (root / "instructions.md").unlink()
    (root / "instructions.md").write_text("changed", encoding="utf-8")
    (root / "journal" / "reverted").symlink_to(outside, target_is_directory=True)

    changed = guard.restore(root / "journal" / "reverted" / "round-1")

    assert changed == ["instructions.md", "journal/reverted"]
    assert (root / "instructions.md").is_symlink() and not list(outside.iterdir())


def test_earlier_copies_are_not_overwritten(tmp_path: Path) -> None:
    root = _project(tmp_path)
    for attempt in ("first", "second"):
        guard = Protected.take(root)
        (root / "spec/concept.md").write_text(attempt, encoding="utf-8")
        guard.restore(tmp_path / "journal" / "reverted" / "unit" / "round-1")

    assert (tmp_path / "journal/reverted/unit/round-1/spec/concept.md").read_text(
        encoding="utf-8"
    ) == "first"
    assert (tmp_path / "journal/reverted/unit/round-1-2/spec/concept.md").read_text(
        encoding="utf-8"
    ) == "second"


def test_links_the_user_already_had_survive(tmp_path: Path) -> None:
    base = tmp_path / "base"
    (tmp_path / "disk" / "proj" / "spec").mkdir(parents=True)
    base.mkdir()
    (base / "journal").symlink_to(tmp_path / "disk", target_is_directory=True)
    root = base / "journal" / "proj"  # reached through a link
    (tmp_path / "store").mkdir()
    (tmp_path / "store" / "PROGRESS.md").write_text("history", encoding="utf-8")
    (root / "journal").symlink_to(tmp_path / "store", target_is_directory=True)
    for name in ("spec/concept.md", "harness.config.yaml"):
        (root / name).write_text("original", encoding="utf-8")
    guard = Protected.take(root)
    (root / "spec/concept.md").write_text("changed", encoding="utf-8")
    (root / "harness.config.yaml").write_text("changed", encoding="utf-8")

    changed = guard.restore(root / "journal" / "reverted" / "unit" / "round-1")

    assert changed == ["harness.config.yaml", "spec/concept.md"]
    assert (base / "journal").is_symlink() and (root / "journal").is_symlink()
    assert (tmp_path / "store" / "PROGRESS.md").is_file()
    assert (root / "spec/concept.md").read_text(encoding="utf-8") == "original"
    kept = tmp_path / "store" / "reverted" / "unit" / "round-1"
    assert (kept / "harness.config.yaml").read_text(encoding="utf-8") == "changed"


def test_a_closed_directory_does_not_stop_the_restore(tmp_path: Path) -> None:
    root = _project(tmp_path)
    guard = Protected.take(root)
    (root / "spec/concept.md").write_text("changed", encoding="utf-8")
    (root / "spec").chmod(0o600)

    changed = guard.restore(tmp_path / "journal" / "reverted" / "unit" / "round-1")

    assert changed == ["spec/concept.md"]
    assert (root / "spec/concept.md").read_text(encoding="utf-8") == "original\n"


def test_copies_are_not_filed_through_a_link_the_call_made(tmp_path: Path) -> None:
    root = _project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    guard = Protected.take(root)
    (root / "spec/concept.md").write_text("changed", encoding="utf-8")
    (root / "journal/reverted").mkdir()
    (root / "journal/reverted/unit").symlink_to(outside, target_is_directory=True)

    changed = guard.restore(root / "journal" / "reverted" / "unit" / "round-1")

    assert not list(outside.iterdir())
    assert "copies of what the call wrote are in" in changed[-1]


def test_a_root_replaced_by_a_link_is_left_alone(tmp_path: Path) -> None:
    root = _project(tmp_path)
    guard = Protected.take(root)
    other = tmp_path / "other"
    other.mkdir()
    (other / "requirements.md").write_text("theirs", encoding="utf-8")
    root.rename(tmp_path / "moved")
    root.symlink_to(other, target_is_directory=True)

    changed = guard.restore(tmp_path / "moved" / "journal" / "reverted" / "unit" / "round-1")

    assert "was replaced" in changed[0]
    assert (other / "requirements.md").read_text(encoding="utf-8") == "theirs"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names are always Unicode")
def test_a_name_that_is_not_utf_8_is_reported_printably(tmp_path: Path) -> None:
    root = _project(tmp_path)
    guard = Protected.take(root)
    (root / "spec" / "tickets").mkdir()
    (root / "spec" / "tickets" / os.fsdecode(b"\xff")).write_text("x", encoding="utf-8")

    changed = guard.restore(root / "journal" / "reverted" / "unit" / "round-1")

    assert changed == ["spec/tickets/\\udcff"]
    "".join(changed).encode("utf-8")
