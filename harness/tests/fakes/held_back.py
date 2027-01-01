"""A project whose parallel run left work behind (PBH-96)."""

from pathlib import Path

import pytest

from harness.adapters.claude_cli import UsageLimitReached
from harness.folder import ProjectFolder
from harness.stages.parallel import Integrator
from harness.workspace import Session
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.projects import make_project
from tests.fakes.stages import make_parallel_stage as make_stage


def hold_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ProjectFolder, str]:
    """A parallel run that finishes T-010 and hits a usage limit merging it."""
    folder, version = make_project(tmp_path, {10: [], 20: []})

    original = Integrator._attempt  # pyright: ignore[reportPrivateUsage]

    def attempt(self: Integrator, session: Session, *args: object, **kwargs: bool) -> object:
        if session.unit_id == "T-010":
            raise UsageLimitReached("limit", kind="usage")
        return original(self, session, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(Integrator, "_attempt", attempt)
        agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})
        with pytest.raises(UsageLimitReached):
            make_stage(folder, version, max_sessions=2).run(folder, agent, rendered_prompt="")
    assert (folder.journal_unit_dir("T-010") / "pending-merge.json").is_file()
    return folder, version
