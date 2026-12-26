"""PBH-69: parallel mode switched off while finished work waits for its merge."""

from dataclasses import replace
from pathlib import Path

import pytest

from harness.adapters.claude_cli import UsageLimitReached
from harness.folder import ProjectFolder
from harness.journal import open_escalations
from harness.stages.parallel import Integrator
from harness.workspace import ProjectNotReady, Session, Workspace, WorkspaceError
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
    assert f"git branch -m {BRANCH} harness/held-back-T-010" in message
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

    kept = "harness/held-back-T-010"
    assert "T-010" in {call[1] for call in agent.calls}
    assert kept in _branches(folder) and BRANCH not in _branches(folder)
    assert any(kept in message and "changed" in message for message in told)
    assert not (folder.journal_unit_dir("T-010") / "pending-merge.json").exists()

    # no later parallel run touches it, also not one that merges the ticket
    folder.write_text(ticket, (folder.read_text(ticket) or "") + "changed again\n")
    make_stage(folder, version).run(folder, ParallelAgent({}), rendered_prompt="")
    assert kept in _branches(folder)


def test_a_parallel_run_keeps_the_held_back_work_of_an_edited_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = _hold_back(tmp_path, monkeypatch)
    ticket = folder.spec_tickets_dir / "010-t.md"
    folder.write_text(ticket, (folder.read_text(ticket) or "") + "\nchanged\n")
    told: list[str] = []

    agent = ParallelAgent({})
    replace(make_stage(folder, version), notify=told.append).run(folder, agent, rendered_prompt="")

    assert "T-010" in {call[1] for call in agent.calls}
    assert "harness/held-back-T-010" in _branches(folder)
    assert any("harness/held-back-T-010" in message for message in told)


def test_git_failing_is_not_taken_for_a_removed_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = _hold_back(tmp_path, monkeypatch)

    def broken(self: Workspace, *args: str, **kwargs: object) -> str:
        raise WorkspaceError("detected dubious ownership")

    monkeypatch.setattr(Workspace, "git", broken)
    agent = ParallelAgent({})

    with pytest.raises(ProjectNotReady, match="git cannot tell.*dubious ownership"):
        replace(make_stage(folder, version), parallel_implementation_enabled=False).run(
            folder, agent, rendered_prompt=""
        )

    assert agent.calls == []
    assert (folder.journal_unit_dir("T-010") / "pending-merge.json").is_file()


def test_other_work_under_the_pending_name_is_not_overwritten(tmp_path: Path) -> None:
    folder, _version = make_project(tmp_path, {10: []})
    workspace = make_workspace(folder)
    workspace.ensure_repo()
    base = workspace.git("rev-parse", "HEAD")
    workspace.git("checkout", "-q", "-b", "earlier")
    folder.write_text(folder.root / "earlier.py", "OLD\n")
    workspace.commit_root("earlier work")
    earlier = workspace.git("rev-parse", "HEAD")
    workspace.git("checkout", "-q", "harness/integration")
    workspace.keep_pending("T-010", earlier)

    workspace.keep_pending("T-010", base)
    workspace.keep_pending("T-010", base)

    assert workspace.git("rev-parse", "harness/held-back-T-010") == earlier
    assert workspace.git("rev-parse", BRANCH) == base
    assert "harness/held-back-T-010-2" not in _branches(folder)


@pytest.mark.parametrize("held_back_before", [False, True], ids=["fresh", "held-back"])
def test_a_git_error_while_merging_keeps_the_finished_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_back_before: bool
) -> None:
    if held_back_before:
        folder, version = _hold_back(tmp_path, monkeypatch)
    else:
        folder, version = make_project(tmp_path, {10: [], 20: []})
    original = Integrator._attempt  # pyright: ignore[reportPrivateUsage]

    def attempt(self: Integrator, session: Session, *args: object, **kwargs: bool) -> object:
        if session.unit_id == "T-010":
            raise WorkspaceError("a hook refused the merge")
        return original(self, session, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Integrator, "_attempt", attempt)
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})

    make_stage(folder, version).run(folder, agent, rendered_prompt="")

    [escalation] = open_escalations(folder)
    assert "kept on harness/held-back-T-010" in escalation.context
    shown = make_workspace(folder).git("show", "harness/held-back-T-010:src/a.py")
    assert shown == "A"
    assert not (folder.journal_unit_dir("T-010") / "pending-merge.json").exists()
