"""PBH-80: parallel mode switched off while a unit's code is only on a branch or
in a worktree. A sequential run must not record the unit as done without it."""

from pathlib import Path

import pytest

from harness.folder import ProjectFolder
from harness.journal import (
    choose_proposal,
    read_kept_code,
    read_progress,
    resolve_escalation,
)
from harness.stages import parallel
from harness.stages.parallel import Integrator
from harness.workspace import Workspace, WorkspaceError
from tests.fakes.configs import PARALLEL_CONFIG
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.pipeline import build
from tests.fakes.scripts import FIXED, clean_files

SEQUENTIAL = PARALLEL_CONFIG.replace(
    "parallel_implementation_enabled: true", "parallel_implementation_enabled: false"
)
KEPT = "harness/escalated-T-010"
CODE = "src/alpha.py"


def _done(folder: ProjectFolder) -> set[str]:
    return {e.ticket for e in read_progress(folder)}


def _implemented(agent: ParallelAgent) -> set[str]:
    return {unit for _kind, unit, _dir, _prompt in agent.calls}


def _branches(root: Path) -> set[str]:
    listing = Workspace(root).git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return set(listing.split())


def _escalate_and_accept(tmp_path: Path) -> Path:
    """A parallel run escalates T-010, keeps its code, and the user accepts."""
    assert SEQUENTIAL != PARALLEL_CONFIG
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer(failing={"T-010"})
    assert orchestrator.run().warnings
    assert KEPT in _branches(folder.root)
    choose_proposal(folder, "T-010", 2, FIXED)
    return folder.root


def _run(tmp_path: Path, config: str, agent: ParallelAgent) -> tuple[object, ProjectFolder]:
    orchestrator, folder = build(tmp_path, config, agent)
    return orchestrator.run(), folder


def test_an_accepted_unit_is_not_done_while_its_code_is_on_a_branch(tmp_path: Path) -> None:
    root = _escalate_and_accept(tmp_path)
    agent = ParallelAgent({})

    result, folder = _run(tmp_path, SEQUENTIAL, agent)

    message = str(result)
    assert "T-010" not in _done(folder)
    assert f"git merge {KEPT}" in message
    assert "git cannot tell" not in message
    assert f"git branch -m {KEPT} harness/held-back-T-010" in message
    assert "parallel_implementation_enabled: true" in message
    assert agent.calls == []
    assert KEPT in _branches(root)


@pytest.mark.parametrize("how", ["merge", "squash"])
def test_code_merged_by_hand_is_recognised(tmp_path: Path, how: str) -> None:
    root = _escalate_and_accept(tmp_path)
    git = Workspace(root).git
    if how == "merge":
        git("merge", "--no-edit", "-q", KEPT)
    else:
        git("merge", "--squash", "-q", KEPT)
        git("commit", "-q", "-m", "by hand")
    agent = ParallelAgent({})

    _result, folder = _run(tmp_path, SEQUENTIAL, agent)

    assert "T-010" in _done(folder)
    assert "T-010" not in _implemented(agent)
    assert (root / CODE).is_file()


def test_after_renaming_the_branch_the_unit_is_implemented_not_accepted(tmp_path: Path) -> None:
    root = _escalate_and_accept(tmp_path)
    Workspace(root).git("branch", "-m", KEPT, "harness/held-back-T-010")
    agent = ParallelAgent(clean_files())

    _result, folder = _run(tmp_path, SEQUENTIAL, agent)

    assert "T-010" in _implemented(agent)
    assert "T-010" in _done(folder)
    assert (root / CODE).is_file()
    assert "harness/held-back-T-010" in _branches(root)


def test_an_interrupted_parallel_unit_is_implemented_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def killed(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Integrator, "integrate", killed)  # reviewed and passed, not merged
        orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
        with pytest.raises(KeyboardInterrupt):
            orchestrator.run()
    assert not (folder.root / CODE).exists()
    interrupted = {b for b in _branches(folder.root) if b.startswith("harness/unit-")}
    assert "harness/unit-T-010" in interrupted
    agent = ParallelAgent(clean_files())

    _result, folder = _run(tmp_path, SEQUENTIAL, agent)

    root = folder.root
    assert "T-010" in _implemented(agent)
    assert (root / CODE).is_file()
    branches = _branches(root)
    assert "harness/held-back-T-010" in branches and "harness/unit-T-010" not in branches
    assert CODE in Workspace(root).git("ls-tree", "-r", "--name-only", "harness/held-back-T-010")


def _kill_during(
    tmp_path: Path, patch: pytest.MonkeyPatch, owner: object, name: str, reviewer: set[str]
) -> ProjectFolder:
    def killed(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    with patch.context() as during:
        during.setattr(owner, name, killed)
        orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
        if reviewer:
            orchestrator.reviewer_adapter = UnitReviewer(failing=reviewer)
        with pytest.raises(KeyboardInterrupt):
            orchestrator.run()
    return folder


def test_a_passed_review_without_any_branch_is_not_taken_as_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _kill_during(tmp_path, monkeypatch, Integrator, "integrate", set())
    workspace = Workspace(folder.root)
    session = workspace.leftover_session("T-010")
    assert session is not None
    workspace.set_aside_session(session)  # as after a kill in a failed merge
    agent = ParallelAgent(clean_files())

    _run(tmp_path, SEQUENTIAL, agent)

    assert "T-010" in _implemented(agent)
    assert (folder.root / CODE).is_file()


def test_a_kill_while_keeping_escalated_code_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _kill_during(tmp_path, monkeypatch, parallel.Workspace, "preserve_branch", {"T-010"})
    choose_proposal(folder, "T-010", 2, FIXED)
    agent = ParallelAgent({})

    result, folder = _run(tmp_path, SEQUENTIAL, agent)

    assert "T-010" not in _done(folder)
    assert "git merge harness/unit-T-010" in str(result)


def test_files_git_does_not_keep_survive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _kill_during(tmp_path, monkeypatch, Integrator, "integrate", set())
    worktrees = Workspace(folder.root).worktrees_dir
    (worktrees / "T-010" / ".env").write_text("KEY=1\n", encoding="utf-8")

    _run(tmp_path, SEQUENTIAL, ParallelAgent(clean_files()))

    kept = list((worktrees.parent / f"{worktrees.name}-held-back").glob("T-010*/.env"))
    assert [p.read_text(encoding="utf-8") for p in kept] == ["KEY=1\n"]


def test_a_project_without_a_parallel_run_does_not_need_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator, folder = build(tmp_path, SEQUENTIAL, ParallelAgent(clean_files()))
    (folder.root / ".git").mkdir()

    def broken(*_args: object, **_kwargs: object) -> str:
        raise WorkspaceError("dubious ownership")

    monkeypatch.setattr(Workspace, "git", broken)

    orchestrator.run()

    assert "T-010" in _done(folder)


def test_an_attempt_that_newer_work_replaced_is_forgotten(tmp_path: Path) -> None:
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer(failing={"T-010"})
    assert orchestrator.run().warnings
    assert read_kept_code(folder, "T-010") is not None
    resolve_escalation(folder, "T-010", "do it differently", FIXED)

    _run(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))

    assert "T-010" in _done(folder)
    assert read_kept_code(folder, "T-010") is None
