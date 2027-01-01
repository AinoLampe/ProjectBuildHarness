"""PBH-61: activating the pending acceptance tests of an epic moves only what
is really in their directory, not what a link there leads to."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.stages.epics import EpicUnits
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.projects import write_project
from tests.fakes.sandbox import epic_sandbox
from tests.fakes.stages import make_epic_stage as make_stage


def _directory_link(link: Path, target: Path) -> None:
    """A junction on Windows (no privilege needed), else a symbolic link."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.mark.parametrize("linked", ["inside", "the directory itself"])
def test_activation_leaves_what_a_link_leads_to(tmp_path: Path, linked: str) -> None:
    folder, version = write_project(tmp_path)
    sandbox = epic_sandbox(folder.root)
    stage = make_stage(folder, version, sandbox, UnitReviewer(sandbox))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_mine.py").write_text("mine", encoding="utf-8")
    pending = folder.spec_epic_acceptance_dir("E01")
    pending.parent.mkdir(parents=True, exist_ok=True)
    if linked == "inside":
        pending.mkdir()
        (pending / "test_ok.py").write_text("ok", encoding="utf-8")
        _directory_link(pending / "link", outside)
    else:
        _directory_link(pending, outside)

    EpicUnits(stage).activate_acceptance_tests(SimpleNamespace(id="E01"))  # type: ignore

    assert (outside / "test_mine.py").read_text(encoding="utf-8") == "mine"
    assert not (folder.tests_e2e_dir("E01") / "link").exists()
    assert not (folder.tests_e2e_dir("E01") / "test_mine.py").exists()
    assert (folder.tests_e2e_dir("E01") / "test_ok.py").exists() == (linked == "inside")
