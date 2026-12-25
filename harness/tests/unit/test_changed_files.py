"""PBH-54: deletions are reported, broken links do not end the run, and the
implementer cannot change the harness's own files."""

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
    pending = tmp_path / "spec" / "acceptance"
    pending.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("mine", encoding="utf-8")
    guard = Protected.take(tmp_path, allowed=pending)

    (tmp_path / "spec/tickets/010.md").write_text("easier", encoding="utf-8")
    (tmp_path / "journal/progress.json").unlink()
    (tmp_path / "journal/progress.json").symlink_to(outside)
    (tmp_path / "harness.config.yaml").unlink()
    (tmp_path / "spec/new.md").write_text("added", encoding="utf-8")
    (pending / "test_e2e.py").write_text("wanted", encoding="utf-8")
    (tmp_path / "journal/run.log").write_text("the harness's own", encoding="utf-8")

    changed = guard.restore("T-010/round-1")

    assert changed == [
        "harness.config.yaml",
        "journal/progress.json",
        "spec/new.md",
        "spec/tickets/010.md",
    ]
    for name in ("spec/tickets/010.md", "journal/progress.json", "harness.config.yaml"):
        assert (tmp_path / name).read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "spec/new.md").exists()
    assert outside.read_text(encoding="utf-8") == "mine"
    assert (pending / "test_e2e.py").exists() and (tmp_path / "journal/run.log").exists()
    kept = tmp_path / "journal/reverted/T-010/round-1/spec/tickets/010.md"
    assert kept.read_text(encoding="utf-8") == "easier"
    assert guard.restore("T-010/round-2") == []
