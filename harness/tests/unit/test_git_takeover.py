"""PBH-59: parallel mode does not commit what the user did not commit, nor
secrets, says where the project now is, and works in a git worktree."""

import subprocess
from pathlib import Path

import pytest

from harness.workspace import INTEGRATION_BRANCH, ProjectNotReady, Workspace


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=u", "-c", "user.email=u@example.com", *args],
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


def _repo(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "src")
    _git(root, "commit", "-q", "-m", "user commit")


@pytest.mark.parametrize("change", ["modified", "untracked", "staged"])
def test_uncommitted_work_stops_the_run_before_any_commit(root: Path, change: str) -> None:
    _repo(root)
    target = root / "src" / ("a.py" if change == "modified" else "new file.py")
    target.write_text("unfinished\n", encoding="utf-8")
    if change == "staged":
        _git(root, "add", "src")

    with pytest.raises(ProjectNotReady) as raised:
        Workspace(root).ensure_repo()

    assert target.name in str(raised.value) and "commit" in str(raised.value)
    assert _git(root, "log", "--format=%s") == "user commit"
    assert _git(root, "branch", "--show-current") == "main"


def test_files_of_the_harness_do_not_count(root: Path) -> None:
    _repo(root)
    for name in ("requirements.md", "harness.config.yaml", "tickets.zip", "spec/concept.md"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")

    Workspace(root).ensure_repo()

    assert "spec/concept.md" in _git(root, "ls-files").splitlines()


@pytest.mark.parametrize("existing_repo", [True, False])
def test_secret_files_are_never_committed_and_named(root: Path, existing_repo: bool) -> None:
    if existing_repo:
        _repo(root)
    secrets = [".env", "src/.env.local", "server.pem"]
    for name in [*secrets, ".env.example"]:
        (root / name).write_text("TOKEN=1", encoding="utf-8")
    if existing_repo:
        _git(root, "add", ".env.example")
        _git(root, "commit", "-q", "-m", "example")
    ws = Workspace(root)

    ws.ensure_repo()
    session = ws.create_session("T-010")
    (session.path / ".env").write_text("made by the agent", encoding="utf-8")
    (session.path / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
    ws.commit_session(session, "unit")

    for ref in ("HEAD", session.branch):
        files = _git(root, "ls-tree", "-r", "--name-only", ref).splitlines()
        assert ".env.example" in files and not set(secrets) & set(files)
    told = " ".join(ws.notices)
    assert all(name in told for name in secrets) and ".env.example" not in told
    assert (root / ".env").read_text(encoding="utf-8") == "TOKEN=1"


def test_a_change_to_an_already_tracked_secret_is_not_committed(root: Path) -> None:
    (root / ".env").write_text("old", encoding="utf-8")
    _repo(root)
    _git(root, "add", "-f", ".env")
    _git(root, "commit", "-q", "-m", "secret by the user")
    ws = Workspace(root)
    ws.ensure_repo()
    (root / ".env").write_text("new", encoding="utf-8")

    ws.commit_root("barrier")

    assert _git(root, "show", "HEAD:.env") == "old"
    assert any("already" in notice and ".env" in notice for notice in ws.notices)


def test_the_change_of_branch_is_said_with_the_way_back(root: Path) -> None:
    _repo(root)
    ws = Workspace(root)

    ws.ensure_repo()

    (notice,) = ws.notices
    assert INTEGRATION_BRANCH in notice and "git checkout main" in notice
    again = Workspace(root)
    again.ensure_repo()
    assert again.notices == []


def test_a_project_that_is_a_git_worktree_works(root: Path, tmp_path: Path) -> None:
    _repo(root)
    linked = tmp_path / "linked"
    _git(root, "worktree", "add", "-q", "-b", "feature", str(linked))
    ws = Workspace(linked)

    ws.ensure_repo()
    session = ws.create_session("T-010")

    assert ws.current_branch() == INTEGRATION_BRANCH
    assert (session.path / "src" / "a.py").is_file()
    assert any("git checkout feature" in notice for notice in ws.notices)


def test_a_secret_a_session_writes_is_named(root: Path) -> None:
    told: list[str] = []
    ws = Workspace(root, notify=told.append)
    ws.ensure_repo()
    session = ws.create_session("T-010")
    (session.path / "test.key").write_text("x", encoding="utf-8")

    ws.commit_session(session, "unit")

    assert "test.key" in told[-1]


def test_a_secret_the_agent_commits_itself_stays_out_of_the_history(root: Path) -> None:
    ws = Workspace(root)
    ws.ensure_repo()
    session = ws.create_session("T-010")
    (session.path / ".env").write_text("TOKEN=1", encoding="utf-8")
    (session.path / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
    _git(session.path, "add", "-A", "-f")
    _git(session.path, "commit", "-q", "-m", "by the agent")

    ws.commit_session(session, "unit")

    assert _git(root, "log", "--format=%H", session.branch, "--", ".env") == ""
    assert "src/b.py" in _git(root, "ls-tree", "-r", "--name-only", session.branch)


def test_removing_a_secret_from_git_is_kept(root: Path) -> None:
    (root / ".env").write_text("old", encoding="utf-8")
    _repo(root)
    _git(root, "add", "-f", ".env")
    _git(root, "commit", "-q", "-m", "secret by the user")
    ws = Workspace(root)
    ws.ensure_repo()
    _git(root, "rm", "-q", "--cached", ".env")
    (root / ".gitignore").write_text(".env\n", encoding="utf-8")

    ws.commit_root("barrier")

    assert ".env" not in _git(root, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def test_a_concept_draft_does_not_count_but_own_e2e_tests_do(root: Path) -> None:
    _repo(root)
    (root / "draft.md").write_text("idea", encoding="utf-8")
    (root / "tests" / "e2e" / "E01").mkdir(parents=True)
    (root / "tests" / "e2e" / "E01" / "test_a.py").write_text("x", encoding="utf-8")
    Workspace(root, input_files=[root / "draft.md"]).ensure_repo()
    _git(root, "checkout", "-q", "main")
    (root / "tests" / "e2e").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "e2e" / "test_own.py").write_text("x", encoding="utf-8")

    with pytest.raises(ProjectNotReady, match="test_own"):
        Workspace(root).ensure_repo()


def test_a_branch_checked_out_elsewhere_is_explained(root: Path, tmp_path: Path) -> None:
    _repo(root)
    _git(root, "worktree", "add", "-q", "-b", INTEGRATION_BRANCH, str(tmp_path / "other"))
    ws = Workspace(root)

    with pytest.raises(ProjectNotReady, match="worktree"):
        ws.ensure_repo()
    assert ws.notices == []


def test_uncommitted_spec_files_of_the_project_count(root: Path) -> None:
    _repo(root)
    (root / "spec" / "models").mkdir(parents=True)
    (root / "spec" / "concept.md").write_text("the harness's", encoding="utf-8")
    (root / "spec" / "models" / "user_spec.rb").write_text("mine", encoding="utf-8")

    with pytest.raises(ProjectNotReady, match="user_spec") as raised:
        Workspace(root).ensure_repo()

    assert "concept.md" not in str(raised.value)
