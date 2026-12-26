"""PBH-69: parallel mode switched off while finished work waits for its merge."""

from dataclasses import replace
from pathlib import Path

import pytest

from harness.adapters.claude_cli import UsageLimitReached
from harness.folder import ProjectFolder
from harness.stages.parallel import Integrator
from harness.workspace import ProjectNotReady, Session, Workspace
from tests.unit.test_parallel import (
    ParallelAgent,
    make_project,
    make_stage,
    merged_files,
    progress_tickets,
)

BRANCH = "harness/pending-T-010"


def _hold_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ProjectFolder, str]:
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


def _branches(folder: ProjectFolder) -> set[str]:
    listing = make_workspace(folder).git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return set(listing.split())


def make_workspace(folder: ProjectFolder) -> Workspace:
    return Workspace(folder.root)


@pytest.mark.parametrize("switch_off", ["enabled", "limit"])
def test_a_sequential_run_stops_instead_of_implementing_held_back_work_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch_off: str
) -> None:
    folder, version = _hold_back(tmp_path, monkeypatch)
    stage = make_stage(folder, version)
    sequential = (
        replace(stage, parallel_implementation_enabled=False)
        if switch_off == "enabled"
        else replace(stage, max_parallel_sessions=1)
    )
    agent = ParallelAgent({})

    with pytest.raises(ProjectNotReady) as stopped:
        sequential.run(folder, agent, rendered_prompt="")

    message = str(stopped.value)
    assert f"T-010 (branch {BRANCH})" in message
    assert "parallel_implementation_enabled: true" in message
    assert f"git branch -m {BRANCH} " in message
    assert agent.calls == []  # nothing was implemented or paid for
    assert BRANCH in _branches(folder)

    # the first way out: parallel mode again merges it without implementing it
    again = ParallelAgent({})
    make_stage(folder, version).run(folder, again, rendered_prompt="")
    assert "T-010" not in {call[1] for call in again.calls}
    assert "src/a.py" in merged_files(folder)


def test_renaming_the_branch_lets_a_sequential_run_implement_the_unit_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = _hold_back(tmp_path, monkeypatch)
    make_workspace(folder).git("branch", "-m", BRANCH, "held-back-T-010")
    agent = ParallelAgent({})

    replace(make_stage(folder, version), parallel_implementation_enabled=False).run(
        folder, agent, rendered_prompt=""
    )

    assert "T-010" in {call[1] for call in agent.calls}
    assert "T-010" in progress_tickets(folder)
    assert "held-back-T-010" in _branches(folder)


def test_held_back_work_of_an_edited_ticket_is_kept_and_announced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = _hold_back(tmp_path, monkeypatch)
    ticket = folder.spec_tickets_dir / "010-t.md"
    folder.write_text(ticket, (folder.read_text(ticket) or "") + "\nchanged\n")
    told: list[str] = []
    agent = ParallelAgent({})

    replace(
        make_stage(folder, version), parallel_implementation_enabled=False, notify=told.append
    ).run(folder, agent, rendered_prompt="")

    assert "T-010" in {call[1] for call in agent.calls}
    assert BRANCH in _branches(folder)
    assert any(BRANCH in message and "changed" in message for message in told)
    assert not (folder.journal_unit_dir("T-010") / "pending-merge.json").exists()
