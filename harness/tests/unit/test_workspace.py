"""Workspace isolation with real temporary git repos (PBH-6)."""

import subprocess
from pathlib import Path

import pytest

from harness.sandbox import Sandbox
from harness.workspace import (
    INTEGRATION_BRANCH,
    Session,
    Workspace,
    WorkspaceError,
    unit_slug,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / "src").mkdir(parents=True)
    (project / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (project / "journal").mkdir()
    (project / "journal" / "progress.json").write_text("[]", encoding="utf-8")
    return project


def test_unit_slug_is_branch_and_path_safe() -> None:
    assert unit_slug("T-010") == "T-010"
    assert unit_slug("E01::close") == "E01--close"


def test_ensure_repo_inits_and_commits_baseline_without_journal(root: Path) -> None:
    ws = Workspace(root)
    head = ws.ensure_repo()
    assert ws.current_branch() == INTEGRATION_BRANCH
    tracked = _git(root, "ls-files").splitlines()
    assert "src/a.py" in tracked
    assert not any(t.startswith("journal/") for t in tracked)
    assert ws.ensure_repo() == head  # idempotent


def test_ensure_repo_keeps_existing_history(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "user commit")
    (root / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
    _git(root, "add", "src/b.py")
    _git(root, "commit", "-q", "-m", "second user commit")
    ws = Workspace(root)
    ws.ensure_repo()
    log = _git(root, "log", "--format=%s").splitlines()
    assert "user commit" in log
    assert "src/b.py" in _git(root, "ls-files").splitlines()
    assert ws.current_branch() == INTEGRATION_BRANCH


def test_ensure_repo_reuses_existing_integration_branch(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    _git(root, "checkout", "-q", "-b", "other")
    ws.ensure_repo()
    assert ws.current_branch() == INTEGRATION_BRANCH


def test_session_is_isolated_from_root_and_other_sessions(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    one = ws.create_session("T-010")
    two = ws.create_session("T-020")
    assert one.path != two.path
    assert (one.path / "src" / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    (one.path / "src" / "new.py").write_text("X = 1\n", encoding="utf-8")
    assert not (root / "src" / "new.py").exists()
    assert not (two.path / "src" / "new.py").exists()
    assert one.base_commit == ws.head()


def test_commit_session_commits_on_its_branch_only(root: Path) -> None:
    ws = Workspace(root)
    base = ws.ensure_repo()
    session = ws.create_session("T-010")
    (session.path / "src" / "new.py").write_text("X = 1\n", encoding="utf-8")
    head = ws.commit_session(session, "T-010: work")
    assert head != base
    assert ws.head() == base
    # nothing changed -> same commit
    assert ws.commit_session(session, "noop") == head


def test_remove_session_deletes_worktree_and_branch(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    session = ws.create_session("T-010")
    ws.remove_session(session)
    assert not session.path.exists()
    assert session.branch not in _git(root, "branch", "--list", "harness/*")


def test_create_session_replaces_leftover_state(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    first = ws.create_session("T-010")
    (first.path / "stale.txt").write_text("old", encoding="utf-8")
    second = ws.create_session("T-010")
    assert second.path == first.path
    assert not (second.path / "stale.txt").exists()


def test_cleanup_stale_removes_worktrees_and_unit_branches(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    a = ws.create_session("T-010")
    b = ws.create_session("T-020")
    removed = ws.cleanup_stale()
    assert sorted(removed) == sorted([a.branch, b.branch])
    assert not a.path.exists() and not b.path.exists()
    assert INTEGRATION_BRANCH in _git(root, "branch", "--list")
    assert ws.cleanup_stale() == []


def test_cleanup_stale_handles_a_directory_that_git_forgot(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    session = ws.create_session("T-010")
    _git(root, "worktree", "remove", "--force", str(session.path))
    session.path.mkdir()  # plain leftover directory
    (session.path / "x").write_text("x", encoding="utf-8")
    ws.cleanup_stale()
    assert not session.path.exists()
    # and create_session copes with the same situation
    session.path.mkdir()
    again = ws.create_session("T-010")
    assert (again.path / "src" / "a.py").exists()


def test_cleanup_without_repo_is_a_noop(root: Path) -> None:
    assert Workspace(root).cleanup_stale() == []


def test_git_failure_raises_workspace_error(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    with pytest.raises(WorkspaceError, match="git"):
        ws.git("checkout", "no-such-branch")


def test_root_changes_are_picked_up_by_later_sessions(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    (root / "src" / "barrier.py").write_text("B = 1\n", encoding="utf-8")
    ws.commit_root("barrier")
    session = ws.create_session("T-030")
    assert (session.path / "src" / "barrier.py").exists()


def test_sandbox_for_root_keeps_policy_and_confines_to_the_worktree(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    session: Session = ws.create_session("T-010")
    base = Sandbox(root=root, network="full", container_image="img:1", mount_path="/w")
    boxed = base.for_root(session.path)
    assert boxed.root == session.path.resolve()
    command = boxed.build_docker_command(["pytest"])
    assert f"{session.path.resolve()}:/w" in command
    assert "img:1" in command
    assert "--network" not in command  # the network allowlist carried over
    assert boxed.agent_network == base.agent_network
    from harness.core.errors import SandboxError

    with pytest.raises(SandboxError):
        boxed.confine(root / "src" / "a.py")


def test_claude_adapter_with_root_moves_review_cwd_and_sandbox(root: Path) -> None:
    from harness.adapters.claude_code import ClaudeCodeAdapter

    calls: list[Path] = []

    def runner(command: list[str], cwd: Path, _stdin: str) -> "subprocess.CompletedProcess[str]":
        calls.append(cwd)
        return subprocess.CompletedProcess(command, 0, '{"result": "x", "is_error": false}', "")

    sandbox = Sandbox(root=root)
    adapter = ClaudeCodeAdapter(
        project_root=root,
        implement_model="m",
        review_model="m",
        process_runner=runner,
        sandbox=sandbox,
        agent_in_container=True,
    )
    other = root.parent / "wt"
    other.mkdir()
    rooted = adapter.with_root(other)
    rooted.inspect("hi")
    assert calls[-1].resolve() == other.resolve() or calls[-1] == other
    assert rooted.sandbox is not None and rooted.sandbox.root == other.resolve()
    assert adapter.project_root == root  # original untouched
    plain = ClaudeCodeAdapter(project_root=root, implement_model="m", review_model="m")
    assert plain.with_root(other).sandbox is None


def test_recording_reviewer_with_root_rebinds_inner_when_supported(root: Path) -> None:
    from harness.budget import BudgetGuard
    from harness.core.clock import FrozenClock
    from harness.folder import ProjectFolder
    from harness.orchestrator import (
        _RecordingReviewerAdapter,  # pyright: ignore[reportPrivateUsage]
    )

    class Inner:
        def __init__(self, where: Path) -> None:
            self.where = where

        def with_root(self, new_root: Path) -> "Inner":
            return Inner(new_root)

        def review(self, *args: object) -> object:
            raise AssertionError

    class Plain:
        def review(self, *args: object) -> object:
            raise AssertionError

    from datetime import UTC, datetime

    guard = BudgetGuard(max_usd_per_run=1, warn_at_usd=1, rate_table={})
    clock = FrozenClock(datetime(2026, 1, 1, tzinfo=UTC))
    folder = ProjectFolder(root)
    wrapper = _RecordingReviewerAdapter(Inner(root), "m", folder, clock, guard)  # type: ignore[arg-type]
    moved = wrapper.with_root(root.parent)
    assert isinstance(moved.inner, Inner) and moved.inner.where == root.parent
    shared = _RecordingReviewerAdapter(Plain(), "m", folder, clock, guard)  # type: ignore[arg-type]
    assert shared.with_root(root.parent).inner is shared.inner


def test_session_links_dependency_directories_from_root(root: Path) -> None:
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").write_text("py", encoding="utf-8")
    ws = Workspace(root, link_paths=[".venv", "node_modules"])  # node_modules absent
    ws.ensure_repo()
    session = ws.create_session("T-001")
    link = session.path / ".venv"
    assert link.is_symlink()
    assert (link / "bin" / "python").read_text(encoding="utf-8") == "py"
    assert not (session.path / "node_modules").exists()


def test_linked_paths_are_never_committed(root: Path) -> None:
    (root / ".venv").mkdir()
    (root / ".venv" / "f").write_text("x", encoding="utf-8")
    ws = Workspace(root, link_paths=[".venv"])
    ws.ensure_repo()
    session = ws.create_session("T-001")
    (session.path / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
    ws.commit_session(session, "work")
    tracked = _git(session.path, "ls-files").split()
    assert "src/b.py" in tracked
    assert not any(name.startswith(".venv") for name in tracked)


def test_link_does_not_replace_tracked_content(root: Path) -> None:
    (root / "vendor").mkdir()
    (root / "vendor" / "lib.py").write_text("L\n", encoding="utf-8")
    ws = Workspace(root, link_paths=["vendor"])
    ws.ensure_repo()  # `vendor` ends up excluded, so it is not tracked
    session = ws.create_session("T-001")
    assert (session.path / "vendor").is_symlink()
    # a path the worktree already has (tracked) is left alone
    ws2 = Workspace(root, link_paths=["src"])
    other = ws2.create_session("T-002")
    assert not (other.path / "src").is_symlink()
    assert (other.path / "src" / "a.py").exists()


def test_a_kept_branch_is_never_overwritten_across_runs(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    kept: list[str] = []
    for content in ("one", "two", "three"):
        session = ws.create_session("T-010")
        (session.path / "src" / "a.py").write_text(content, encoding="utf-8")
        ws.commit_session(session, content)
        kept.append(ws.preserve_branch(session))
        ws.cleanup_stale()

    assert len(set(kept)) == 3
    assert [_git(root, "show", f"{name}:src/a.py") for name in kept] == ["one", "two", "three"]


def test_work_already_kept_gets_no_second_branch(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    session = ws.create_session("T-010")
    (session.path / "src" / "a.py").write_text("x", encoding="utf-8")
    commit = ws.commit_session(session, "work")
    first = ws.preserve_branch(session)

    again = ws.create_session("T-010")
    assert ws.restore(again, commit)
    _git(again.path, "reset", "-q", "--hard", commit)

    assert ws.preserve_branch(again) == first


def test_removing_a_session_leaves_the_linked_directory_alone(root: Path) -> None:
    (root / ".venv").mkdir()
    (root / ".venv" / "keep").write_text("x", encoding="utf-8")
    ws = Workspace(root, link_paths=[".venv"])
    ws.ensure_repo()
    session = ws.create_session("T-001")

    ws.remove_session(session)

    assert not session.path.exists()
    assert (root / ".venv" / "keep").read_text(encoding="utf-8") == "x"


def test_a_link_that_cannot_be_created_says_what_to_do(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows allows symbolic links only with Developer Mode or elevation."""
    (root / ".venv").mkdir()
    ws = Workspace(root, link_paths=[".venv"])
    ws.ensure_repo()

    def refused(*_args: object, **_kwargs: object) -> None:
        raise OSError("A required privilege is not held by the client")

    monkeypatch.setattr(Path, "symlink_to", refused)

    with pytest.raises(WorkspaceError, match="parallel_link_paths"):
        ws.create_session("T-001")
