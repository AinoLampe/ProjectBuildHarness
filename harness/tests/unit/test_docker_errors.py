"""PBH-40: a Docker or container problem is a setup problem, not a failing test."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.cli import app
from harness.config import HarnessConfig
from harness.contracts import CheckCommands
from harness.core.clock import Clock, FrozenClock
from harness.core.errors import SandboxError, SandboxSetupError
from harness.folder import ProjectFolder
from harness.journal import read_acceptance_baseline, read_rounds
from harness.orchestrator import Orchestrator, OrchestratorResult
from harness.sandbox import CommandResult, Sandbox
from harness.stages.implement import parse_epic_file
from tests.fakes.docker import linux_docker
from tests.fakes.fake_coding import FakeCodingAgent
from tests.fakes.fake_orchestrator import StubOrchestrator
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.projects import seed_project, write_project
from tests.fakes.sandbox import ScriptedSandbox, epic_sandbox
from tests.fakes.scripts import FIXED, TEST_E01, run_of, two_epic_script
from tests.fakes.stages import make_epic_stage as make_stage

REAL_PREFLIGHT = Sandbox.preflight


def _stub_orchestrator(monkeypatch: pytest.MonkeyPatch, result: OrchestratorResult) -> None:
    def _build(folder: ProjectFolder, config: HarnessConfig, clock: Clock) -> StubOrchestrator:
        return StubOrchestrator(result)

    monkeypatch.setattr(cli_module, "build_orchestrator", _build)


def _fake_docker(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, tuple[int, str]]
) -> list[list[str]]:
    """Replace `subprocess.run`: `answers` maps the docker sub-command
    (`run`, `info`, `image`, `pull`) to (exit code, stderr)."""
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        code, stderr = answers.get(argv[1], (0, ""))
        return subprocess.CompletedProcess(args=argv, returncode=code, stdout="", stderr=stderr)

    monkeypatch.setattr("harness.sandbox.run_process", _run)
    return calls


@pytest.mark.parametrize("code", [125, 126, 127])
def test_docker_and_missing_command_exit_codes_are_setup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _fake_docker(monkeypatch, {"run": (code, "docker: Error response from daemon: boom")})
    with pytest.raises(SandboxSetupError, match="boom") as raised:
        Sandbox(root=tmp_path).run(["pytest"])
    assert f"exit code {code}" in str(raised.value)
    with pytest.raises(SandboxSetupError):
        Sandbox(root=tmp_path).run_agent(["claude"])


@pytest.mark.parametrize("code", [1, 2, 5])
def test_ordinary_exit_codes_stay_command_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _fake_docker(monkeypatch, {"run": (code, "tests failed")})
    assert Sandbox(root=tmp_path).run(["pytest"]).exit_code == code


@pytest.mark.parametrize("code", [126, 127])
def test_126_and_127_from_inside_the_command_stay_failed_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _fake_docker(monkeypatch, {"run": (code, "sh: 1: jest: not found")})
    assert Sandbox(root=tmp_path).run(["npm", "test"]).exit_code == code


def test_a_missing_python_module_is_a_setup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_docker(monkeypatch, {"run": (1, "/usr/bin/python: No module named pytest")})
    with pytest.raises(SandboxSetupError, match="module pytest is missing"):
        Sandbox(root=tmp_path).run(["python", "-m", "pytest"])


@pytest.mark.parametrize("call", ["run", "review"])
def test_the_in_container_agent_reports_docker_errors_as_setup_errors(
    tmp_path: Path, call: str
) -> None:
    def _runner(argv: list[str], cwd: Path, _stdin: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 125, "", "docker: Error response from daemon: x")

    box = Sandbox(root=tmp_path)
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="m",
        review_model="m",
        process_runner=_runner,
        sandbox=box,
        agent_in_container=True,
    )
    with pytest.raises(SandboxSetupError):
        if call == "run":
            adapter.run(tmp_path, "do it", box)
        else:
            adapter.review("T-010", [], "", "", "review it")


@pytest.mark.parametrize(("code", "red"), [(2, True), (0, False)])
def test_for_other_test_tools_every_non_zero_baseline_is_red(
    tmp_path: Path, code: int, red: bool
) -> None:
    folder, version = write_project(tmp_path)

    class Make(ScriptedSandbox):
        def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
            exit_code = code if command[0] == "make" else 0
            return CommandResult(exit_code=exit_code, stdout="", stderr="")

    stage = make_stage(folder, version, Make(folder.root), UnitReviewer(Make(folder.root)))
    stage._checks = CheckCommands(test=["make", "test"], test_scope_style="none")  # pyright: ignore[reportPrivateUsage]
    epic = parse_epic_file(
        folder.spec_epic_md("E01", "core"),
        folder.read_text(folder.spec_epic_md("E01", "core")) or "",
    )
    folder.write_text(folder.root / TEST_E01, "def test_x():\n    pass\n")

    stage._acceptance_objective(epic)  # pyright: ignore[reportPrivateUsage]

    baseline = read_acceptance_baseline(folder, "E01")
    assert baseline is not None and baseline.expected_red is red


def test_an_unreachable_daemon_that_exits_1_is_a_setup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = "failed to connect to the docker API at unix:///x.sock"
    _fake_docker(monkeypatch, {"run": (1, message), "info": (1, message)})
    with pytest.raises(SandboxSetupError, match="not running"):
        Sandbox(root=tmp_path).run(["pytest"])


def test_test_output_that_quotes_a_daemon_message_is_still_a_test_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_docker(monkeypatch, {"run": (1, "Cannot connect to the Docker daemon")})
    assert Sandbox(root=tmp_path).run(["pytest"]).exit_code == 1


def test_preflight_passes_with_a_running_daemon_and_a_local_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_docker(monkeypatch, {})
    REAL_PREFLIGHT(Sandbox(root=tmp_path, container_image="img:1"))
    assert [c[1] for c in calls] == ["info", "image"]


def test_preflight_pulls_a_missing_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_docker(monkeypatch, {"image": (1, "No such image")})
    REAL_PREFLIGHT(Sandbox(root=tmp_path, container_image="img:1"))
    assert calls[-1] == ["docker", "pull", "img:1"]


def test_preflight_fails_when_the_image_cannot_be_provided(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_docker(monkeypatch, {"image": (1, ""), "pull": (1, "pull access denied")})
    with pytest.raises(SandboxSetupError, match="img:1.*sandbox.container_image"):
        REAL_PREFLIGHT(Sandbox(root=tmp_path, container_image="img:1"))


def test_preflight_fails_when_the_daemon_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_docker(monkeypatch, {"info": (1, "cannot connect")})
    with pytest.raises(SandboxSetupError, match="Start Docker"):
        REAL_PREFLIGHT(Sandbox(root=tmp_path))
    assert {c[1] for c in calls} == {"info"}


def test_preflight_fails_without_a_docker_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("docker")

    monkeypatch.setattr("harness.sandbox.run_process", _missing)
    with pytest.raises(SandboxSetupError):
        REAL_PREFLIGHT(Sandbox(root=tmp_path))


def test_run_command_stops_before_anything_when_the_preflight_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_project(tmp_path)

    def _fail(self: Sandbox) -> None:
        raise SandboxSetupError("Docker is not running. Start Docker.")

    def _never(*_args: object) -> None:
        raise AssertionError("no orchestrator may be built")

    monkeypatch.setattr(Sandbox, "preflight", _fail)
    monkeypatch.setattr(cli_module, "build_orchestrator", _never)

    result = CliRunner().invoke(app, ["run", "--project", str(tmp_path)])

    assert result.exit_code == 1
    assert "Start Docker" in result.output


def test_run_command_skips_the_preflight_when_nothing_runs_in_a_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = seed_project(tmp_path)
    config = folder.read_text(folder.harness_config_yaml) or ""
    folder.write_text(
        folder.harness_config_yaml,
        config + "\nimplementation:\n  review: { require_tests_green: false }\n"
        "  epics: { acceptance_tests: false }\n",
    )

    def _fail(self: Sandbox) -> None:
        raise AssertionError("Docker is not needed")

    done = OrchestratorResult(completed_stages=["implement"], halted=False, halt_reason=None)
    monkeypatch.setattr(Sandbox, "preflight", _fail)
    _stub_orchestrator(monkeypatch, done)

    assert CliRunner().invoke(app, ["run", "--project", str(tmp_path)]).exit_code == 0


def test_run_command_reports_a_setup_error_with_its_own_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_project(tmp_path)
    halted = OrchestratorResult(
        completed_stages=["tickets"],
        halted=True,
        halt_reason="setup_error",
        warnings=["Docker is not running"],
    )
    _stub_orchestrator(monkeypatch, halted)

    result = CliRunner().invoke(app, ["run", "--project", str(tmp_path)])

    assert result.exit_code == 7
    assert "Docker is not running" in result.stdout
    assert "resume" in result.stdout


def _nothing(self: Orchestrator) -> None:
    return None


def test_the_orchestrator_halts_on_a_setup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = seed_project(tmp_path)

    def _boom(self: Orchestrator, completed: list[str]) -> OrchestratorResult:
        raise SandboxSetupError("image gone")

    monkeypatch.setattr(Orchestrator, "_run_stages", _boom)
    monkeypatch.setattr(Orchestrator, "_record_backend", _nothing)
    orchestrator = object.__new__(Orchestrator)
    orchestrator.folder = folder
    orchestrator.clock = FrozenClock(FIXED)

    result = orchestrator.run()

    assert result.halted
    assert result.halt_reason == "setup_error"
    assert result.warnings == ["image gone"]


class BrokenDocker(ScriptedSandbox):
    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        raise SandboxSetupError("Docker is not running")


def test_a_docker_error_uses_no_review_round_and_the_run_resumes(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    broken = BrokenDocker(folder.root)
    stage = make_stage(folder, version, broken, UnitReviewer(broken), acceptance=False)
    agent = FakeCodingAgent([run_of("t010")])

    with pytest.raises(SandboxError):
        stage.run(folder, agent, "")

    assert len(agent.calls) == 1
    assert read_rounds(folder, "T-010") == []

    healthy = epic_sandbox(folder.root)
    resumed = make_stage(folder, version, healthy, UnitReviewer(healthy), acceptance=False)
    resumed.run(folder, FakeCodingAgent([run_of(f"t0{n}0") for n in (1, 2, 3)]), "")
    assert len(read_rounds(folder, "T-010")) == 1


class BaselineExit(ScriptedSandbox):
    """The acceptance baseline of the first round exits with `code`."""

    def __init__(self, root: Path, code: int) -> None:
        super().__init__(root, red_pending_tests=True)
        self.code = code

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        result = super().run(command)
        if command[0] == "pytest" and command[-1].startswith("spec/") and self.code != 1:
            code, self.code = self.code, 1
            return CommandResult(exit_code=code, stdout="no tests ran", stderr="")
        return result


@pytest.mark.parametrize("code", [2, 4, 5])
def test_a_pytest_baseline_without_a_failed_test_is_not_red(tmp_path: Path, code: int) -> None:
    folder, version = write_project(tmp_path)
    sandbox = BaselineExit(folder.root, code)
    reviewer = UnitReviewer(sandbox)
    stage = make_stage(folder, version, sandbox, reviewer)
    body = "def test_e01():\n    raise AssertionError\n"
    script = two_epic_script()
    script.insert(1, run_of("e01 tests fixed", **{TEST_E01: body + "# fixed\n"}))

    stage.run(folder, FakeCodingAgent(script), "")

    rounds = read_rounds(folder, "E01::acceptance-test")
    assert len(rounds) == 2
    assert [f.id for f in rounds[0].findings.findings] == ["F-OBJ-B1"]
    assert "did not run" in rounds[0].findings.findings[0].description
    baseline = read_acceptance_baseline(folder, "E01")
    assert baseline is not None and baseline.expected_red


@pytest.mark.skipif(not linux_docker(), reason="requires a Docker daemon for Linux containers")
def test_real_docker_reports_a_missing_command_as_a_setup_error(tmp_path: Path) -> None:
    sandbox = Sandbox(root=tmp_path, container_image="alpine:latest")
    REAL_PREFLIGHT(sandbox)
    with pytest.raises(SandboxSetupError, match="not found"):
        sandbox.run(["no-such-command"])
    assert sandbox.run(["false"]).exit_code == 1
