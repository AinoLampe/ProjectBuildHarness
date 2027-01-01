"""PBH-58: the dependencies linked into a session are in its container too."""

import sys
from pathlib import Path

import pytest

from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.sandbox import Sandbox
from harness.workspace import Workspace
from tests.fakes.docker import default_image_built as _default_image_built
from tests.fakes.projects import make_project
from tests.fakes.stages import make_parallel_stage as make_stage

windows_paths_cannot_be_mounted = pytest.mark.skipif(
    sys.platform == "win32",
    reason="a Windows link target cannot be a path in a Linux container (documented)",
)


def _session_sandbox(tmp_path: Path) -> tuple[Path, Path, Sandbox]:
    folder, version = make_project(tmp_path, {10: []})
    (folder.root / "node_modules").mkdir()
    (folder.root / "node_modules" / "dependency.txt").write_text("installed", encoding="utf-8")
    stage = make_stage(folder, version)
    stage.sandbox = Sandbox(root=folder.root)
    stage.parallel_link_paths = ("node_modules", ".venv")  # .venv does not exist
    workspace = Workspace(folder.root, link_paths=stage.parallel_link_paths)
    workspace.ensure_repo()
    session = workspace.create_session("T-010")
    return folder.root.resolve(), session.path, stage.session_view(session.path).sandbox


@windows_paths_cannot_be_mounted
def test_a_session_container_mounts_the_linked_dependencies_read_only(tmp_path: Path) -> None:
    root, worktree, sandbox = _session_sandbox(tmp_path)

    command = sandbox.build_docker_command(["true"])

    source = root / "node_modules"
    mounts = [command[i + 1] for i, part in enumerate(command) if part == "-v"]
    # at the host's path, where the link in the session's folder points
    assert mounts == [f"{worktree.resolve()}:/workspace", f"{source}:{source}:ro"]


def test_only_links_the_harness_made_are_mounted(tmp_path: Path) -> None:
    _root, worktree, _sandbox = _session_sandbox(tmp_path)
    (worktree / "node_modules").unlink()
    (worktree / "node_modules").symlink_to(tmp_path, target_is_directory=True)
    folder, version = make_project(tmp_path / "other", {10: []})
    stage = make_stage(folder, version)
    stage.sandbox = Sandbox(root=folder.root)
    stage.parallel_link_paths = ("node_modules",)

    command = stage.session_view(worktree).sandbox.build_docker_command(["true"])

    assert command.count("-v") == 1


@pytest.mark.skipif(not _default_image_built(), reason="needs Docker and the built default image")
def test_a_real_container_reads_but_cannot_change_the_linked_dependencies(tmp_path: Path) -> None:
    root, _worktree, sandbox = _session_sandbox(tmp_path)

    read = sandbox.run(["cat", "node_modules/dependency.txt"])
    write = sandbox.run(["sh", "-c", "echo changed > node_modules/dependency.txt"])

    assert read.exit_code == 0 and read.stdout == "installed", read.stderr
    assert write.exit_code != 0
    assert (root / "node_modules" / "dependency.txt").read_text(encoding="utf-8") == "installed"


@windows_paths_cannot_be_mounted
def test_an_in_container_reviewer_gets_the_same_mounts(tmp_path: Path) -> None:
    root, worktree, _sandbox = _session_sandbox(tmp_path)
    reviewer = ClaudeCodeAdapter(
        implement_model="m",
        review_model="m",
        project_root=root,
        sandbox=Sandbox(root=root),
        agent_in_container=True,
    ).with_root(worktree, read_only=[root / "node_modules"])

    assert reviewer.sandbox is not None
    assert f"{root}/node_modules:{root}/node_modules:ro" in reviewer.sandbox.build_docker_command(
        []
    )


def test_a_project_under_the_mount_path_is_not_mounted_onto_itself(tmp_path: Path) -> None:
    sandbox = Sandbox(root=tmp_path, read_only=[Path("/workspace/node_modules")])

    assert sandbox.build_docker_command(["true"]).count("-v") == 1
