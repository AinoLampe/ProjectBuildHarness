"""PBH-80: parallel mode switched off while a unit's code is only on a branch or
in a worktree. A sequential run must not record the unit as done without it."""

from pathlib import Path

import pytest

from harness.folder import ProjectFolder
from harness.journal import choose_proposal, read_progress
from harness.stages.parallel import Integrator
from harness.workspace import Workspace
from tests.fakes.fake_parallel import ParallelAgent, UnitReviewer
from tests.test_e2e_parallel import PARALLEL_CONFIG, build, clean_files
from tests.test_e2e_pipeline import FIXED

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
    orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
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
