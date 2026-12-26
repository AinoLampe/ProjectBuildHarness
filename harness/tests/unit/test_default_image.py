"""PBH-41: the default container image is provided, built with one documented
command, and runs commands as the host user."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from harness.adapters.text import TokenUsage
from harness.config import SandboxConfig
from harness.core.errors import SandboxSetupError
from harness.journal import read_progress
from harness.sandbox import DEFAULT_IMAGE, DEFAULT_IMAGE_BUILD, Sandbox
from harness.stages.review import run_objective_checks
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_reviewer import review_result
from tests.unit.test_implement_stage import FakeReviewerAdapter, make_stage, setup_project

HARNESS_DIR = Path(__file__).resolve().parents[2]
REAL_PREFLIGHT = Sandbox.preflight


def test_the_image_definition_and_its_build_command_are_in_the_repository() -> None:
    assert (HARNESS_DIR / "docker" / "devcontainer" / "Dockerfile").is_file()
    assert DEFAULT_IMAGE_BUILD in (HARNESS_DIR / "docs" / "container-image.md").read_text("utf-8")
    assert SandboxConfig().container_image == DEFAULT_IMAGE


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="needs POSIX user ids")
def test_containers_run_as_the_host_user(tmp_path: Path) -> None:
    command = Sandbox(root=tmp_path).build_docker_command(["pytest"])
    assert command[command.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert "--env=HOME=/tmp" in command
    per_session = Sandbox(root=tmp_path, run_as_host_user=False).for_root(tmp_path)
    assert "--user" not in per_session.build_docker_command(["pytest"])


def test_the_default_image_is_never_pulled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, int(argv[1] == "image"), "", "")

    monkeypatch.setattr("harness.sandbox.run_process", _run)
    with pytest.raises(SandboxSetupError, match="docker build -t harness.invalid/devcontainer"):
        REAL_PREFLIGHT(Sandbox(root=tmp_path))
    assert [c[1] for c in calls] == ["info", "image"]
    command = Sandbox(root=tmp_path).build_docker_command(["pytest"])
    assert command[command.index("--pull") + 1] == "never"
    assert "--pull" not in Sandbox(root=tmp_path, container_image="x").build_docker_command(["y"])


def test_the_default_image_name_cannot_be_on_a_public_registry() -> None:
    """`.invalid` is reserved: no registry can ever answer there (PBH-72)."""
    registry = DEFAULT_IMAGE.split("/")[0]
    assert registry.endswith(".invalid")


@pytest.mark.parametrize(
    "old",
    [
        "harness/devcontainer",
        "harness/devcontainer:latest",
        "harness/devcontainer:2",
        "harness/devcontainer@sha256:" + "0" * 64,
        "docker.io/harness/devcontainer:latest",
        "index.docker.io/harness/devcontainer",
        "registry-1.docker.io/harness/devcontainer:2",
        "registry.hub.docker.com/harness/devcontainer",
        "docker.io:443/harness/devcontainer:latest",
        "Docker.IO/harness/devcontainer",
    ],
)
def test_the_old_name_is_refused_with_what_to_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("harness.sandbox.run_process", _run)
    sandbox = Sandbox(root=tmp_path, container_image=old)

    with pytest.raises(SandboxSetupError) as refused:
        REAL_PREFLIGHT(sandbox)

    assert f"sandbox.container_image: {DEFAULT_IMAGE}" in str(refused.value)
    assert f"docker tag harness/devcontainer:latest {DEFAULT_IMAGE}" in str(refused.value)
    assert [c[1] for c in calls] == ["info"]
    # and no container starts from it either
    with pytest.raises(SandboxSetupError):
        sandbox.build_docker_command(["y"])


@pytest.mark.parametrize("spelling", ["harness.invalid/devcontainer"])
def test_other_spellings_of_the_default_image_are_not_pulled_either(
    tmp_path: Path, spelling: str
) -> None:
    command = Sandbox(root=tmp_path, container_image=spelling).build_docker_command(["y"])
    assert command[command.index("--pull") + 1] == "never"


def test_preflight_works_without_the_security_options_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, int("--format" in argv), "", "")

    monkeypatch.setattr("harness.sandbox.run_process", _run)
    REAL_PREFLIGHT(Sandbox(root=tmp_path))


def test_rootless_docker_needs_the_image_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, '["name=rootless"]', "")

    monkeypatch.setattr("harness.sandbox.run_process", _run)
    with pytest.raises(SandboxSetupError, match="sandbox.user: image"):
        REAL_PREFLIGHT(Sandbox(root=tmp_path))
    REAL_PREFLIGHT(Sandbox(root=tmp_path, run_as_host_user=False))


def _default_image_built() -> bool:
    if shutil.which("docker") is None:
        return False
    inspect = ["docker", "image", "inspect", DEFAULT_IMAGE]
    return subprocess.run(inspect, capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _default_image_built(), reason="needs Docker and the built default image")
def test_the_default_checks_pass_on_a_new_project_without_a_network(tmp_path: Path) -> None:
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "__init__.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_add.py").write_text(
        "import pytest\n\nfrom app import add\n\n\n"
        '@pytest.mark.parametrize("a", [1])\n'
        "def test_add(a: int) -> None:\n    assert add(a, 2) == 3\n",
        encoding="utf-8",
    )

    result = run_objective_checks(Sandbox(root=tmp_path), [])

    assert result.all_passed, result.output
    if hasattr(os, "getuid"):
        assert {p.stat().st_uid for p in tmp_path.rglob("*")} == {os.getuid()}


@pytest.mark.skipif(not _default_image_built(), reason="needs Docker and the built default image")
def test_the_implementation_stage_runs_with_the_default_sandbox(tmp_path: Path) -> None:
    """The stage with real containers; only the agent and reviewer are fakes."""
    folder, version = setup_project(tmp_path)
    stage = make_stage(folder, version)
    stage.sandbox = Sandbox(root=folder.root)
    stage.reviewer = FakeReviewerAdapter(
        verdicts=[review_result(passed=True, reasons=[], usage=TokenUsage(0, 0))]
    )
    module = "def one() -> int:\n    return 1\n"
    test = "from app import one\n\n\ndef test_one() -> None:\n    assert one() == 1\n"
    writes = {"src/app/__init__.py": module, "tests/test_one.py": test}
    agent = FakeCodingAgent([ScriptedRun(agent_ok(), writes=writes), ScriptedRun(agent_ok())])

    stage.run(folder, agent, "")

    assert {e.ticket for e in read_progress(folder)} >= {"T-010", "T-020", "E01::close"}
