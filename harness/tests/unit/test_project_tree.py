"""PBH-67: one set of rules for what belongs to the project."""

import os
from pathlib import Path

import pytest

from harness.core.clock import FrozenClock
from harness.protected import Protected
from harness.stages.implement import snapshot_tree
from harness.stages.survey import SurveyStage, build_inventory, is_greenfield
from harness.tree import project_files
from tests.fakes.fake_inspector import FakeInspector, inspect_result
from tests.fakes.projects import make_project
from tests.fakes.scripts import FIXED

_KEPT = [
    "packages/a/spec/a_spec.rb",
    "packages/a/journal/x.py",
    "packages/a/package.json",
    "spec/models/user_spec.rb",
    "src/build/tool.py",
    "src/x.py",
]
_IGNORED = [
    "spec/concept.md",
    "journal/progress.json",
    "harness.config.yaml",
    "dist/a.js",
    "build/a.js",
    "target/a.class",
    "packages/a/dist/a.js",
    "packages/a/node_modules/m/i.js",
]


def _tree(root: Path) -> None:
    for name in [*_KEPT, *_IGNORED]:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x\n", encoding="utf-8")


def test_survey_and_change_detection_see_the_same_files(tmp_path: Path) -> None:
    _tree(tmp_path)

    seen = sorted(p.relative_to(tmp_path).as_posix() for p in snapshot_tree(tmp_path))
    inventory = build_inventory(tmp_path)

    assert seen == sorted(_KEPT)
    assert inventory.total_files == len(_KEPT)
    assert {"packages/a/spec", "spec"} <= set(inventory.test_dirs)


def test_ignored_folders_are_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tree(tmp_path)
    read: list[str] = []
    scandir = os.scandir

    def recording(path: str) -> object:
        read.append(Path(path).relative_to(tmp_path).as_posix())
        return scandir(path)

    monkeypatch.setattr(os, "scandir", recording)

    assert len(list(project_files(tmp_path))) == len(_KEPT)

    assert "packages/a/spec" in read
    assert not [p for p in read if p.endswith(("node_modules", "dist", "target"))]


def test_the_projects_own_spec_files_stay_writable(tmp_path: Path) -> None:
    _tree(tmp_path)
    guard = Protected.take(tmp_path)
    (tmp_path / "spec/models/user_spec.rb").write_text("new test", encoding="utf-8")
    (tmp_path / "spec/concept.md").write_text("changed", encoding="utf-8")

    changed = guard.restore(tmp_path / "journal" / "reverted" / "u" / "round-1")

    assert changed == ["spec/concept.md"]


def test_a_spec_folder_of_the_project_is_warned_about(tmp_path: Path) -> None:
    folder, _version = make_project(tmp_path, {10: []})
    told: list[str] = []
    stage = SurveyStage(folder=folder, clock=FrozenClock(FIXED), warn=told.append)
    stage.run(folder, FakeInspector([inspect_result()]), "")
    assert told == []  # only the harness's own entries

    (folder.spec_dir / "models").mkdir()
    (folder.spec_dir / "models" / "user_spec.rb").write_text("x", encoding="utf-8")
    assert not is_greenfield(folder.root)
    stage.run(folder, FakeInspector([inspect_result()]), "")

    assert len(told) == 1 and "spec" in told[0]
