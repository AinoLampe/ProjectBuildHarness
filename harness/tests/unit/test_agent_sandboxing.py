"""Agent network policy and in-container `claude -p` (T-740): the pure
command construction, the adapter's argv in both modes, and the wiring.
No Docker is executed anywhere in this module."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.cli import app
from harness.config import ModelRoute, SandboxConfig, load_config
from harness.core.clock import FrozenClock
from harness.core.errors import AdapterError
from harness.folder import ProjectFolder
from harness.sandbox import Sandbox
from tests.unit.test_cli import VALID_CONFIG, seed_project
from tests.unit.test_orchestrator import FIXED

SECRET = "sk-ant-this-must-never-appear-in-an-argv"
ENVELOPE = json.dumps(
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "done",
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
)


def option_value(command: list[str], flag: str) -> str:
    return command[command.index(flag) + 1]


# -- Sandbox command construction -----------------------------------------


def test_an_agent_network_omits_network_none_and_passes_the_key_by_name(tmp_path: Path) -> None:
    sandbox = Sandbox(root=tmp_path)
    command = sandbox.build_docker_command(
        ["claude", "-p", "hi"], network=["api.anthropic.com"], env=["ANTHROPIC_API_KEY"]
    )
    assert "--network" not in command
    assert option_value(command, "-e") == "ANTHROPIC_API_KEY"  # a name, never KEY=value
    assert not any("=" in part for part in command[command.index("-e") : command.index("-e") + 2])


def test_an_empty_network_override_means_network_none(tmp_path: Path) -> None:
    sandbox = Sandbox(root=tmp_path, network=["pypi.org"])  # the instance policy allows a network
    command = sandbox.build_docker_command(["x"], network=[])
    assert option_value(command, "--network") == "none"


def test_without_an_override_the_instance_policy_applies(tmp_path: Path) -> None:
    assert option_value(Sandbox(root=tmp_path).build_docker_command(["pytest"]), "--network") == (
        "none"
    )
    open_box = Sandbox(root=tmp_path, network=["pypi.org"])
    assert "--network" not in open_box.build_docker_command(["pytest"])


def test_env_passthrough_never_puts_the_value_in_the_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    command = Sandbox(root=tmp_path).build_docker_command(["x"], env=["ANTHROPIC_API_KEY"])
    assert "ANTHROPIC_API_KEY" in command
    assert all(SECRET not in part for part in command)


def test_the_env_flags_come_before_the_image_and_the_command(tmp_path: Path) -> None:
    sandbox = Sandbox(root=tmp_path, container_image="img:1")
    command = sandbox.build_docker_command(["claude"], env=["A", "B"])
    assert command.index("-e") < command.index("img:1") < command.index("claude")
    assert command.count("-e") == 2


def test_the_default_agent_network_is_the_api_host(tmp_path: Path) -> None:
    assert Sandbox(root=tmp_path).agent_network == ["api.anthropic.com"]
    assert Sandbox(root=tmp_path, agent_network=[]).agent_network == []


class CapturedRun:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **_kwargs: object) -> "subprocess.CompletedProcess[str]":
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")


def test_test_commands_are_unaffected_by_the_agent_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = CapturedRun()
    monkeypatch.setattr("harness.sandbox.run_process", captured)
    sandbox = Sandbox(root=tmp_path, agent_network=["api.anthropic.com"])

    sandbox.run(["pytest"])

    assert option_value(captured.commands[0], "--network") == "none"
    assert "-e" not in captured.commands[0]


def test_run_agent_uses_the_agent_network_and_the_named_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = CapturedRun()
    monkeypatch.setattr("harness.sandbox.run_process", captured)
    sandbox = Sandbox(root=tmp_path, agent_network=["api.anthropic.com"])

    result = sandbox.run_agent(["claude", "-p", "hi"], env=["ANTHROPIC_API_KEY"])

    assert result.exit_code == 0
    assert "--network" not in captured.commands[0]
    assert option_value(captured.commands[0], "-e") == "ANTHROPIC_API_KEY"
    assert captured.commands[0][-3:] == ["claude", "-p", "hi"]


# -- the adapter -----------------------------------------------------------


class Runner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.cwds: list[Path] = []

    def __call__(
        self, command: list[str], cwd: Path, _stdin: str
    ) -> "subprocess.CompletedProcess[str]":
        self.commands.append(command)
        self.cwds.append(cwd)
        return subprocess.CompletedProcess(command, 0, stdout=ENVELOPE, stderr="")


def adapter_for(
    tmp_path: Path,
    runner: Runner,
    *,
    in_container: bool,
    passthrough: list[str] | None = None,
) -> tuple[ClaudeCodeAdapter, Sandbox]:
    sandbox = Sandbox(root=tmp_path, container_image="harness/devcontainer:latest")
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="claude-sonnet-4-6",
        review_model="claude-opus-4-8",
        process_runner=runner,
        sandbox=sandbox,
        agent_in_container=in_container,
        agent_env_passthrough=passthrough if passthrough is not None else ["ANTHROPIC_API_KEY"],
    )
    return adapter, sandbox


def test_in_container_run_builds_docker_run_claude_with_the_mount_path_and_the_deny_list(
    tmp_path: Path,
) -> None:
    runner = Runner()
    adapter, sandbox = adapter_for(tmp_path, runner, in_container=True)

    adapter.run(tmp_path, "do it", sandbox)

    command = runner.commands[0]
    assert command[:2] == ["docker", "run"]
    assert option_value(command, "-w") == "/workspace"  # the mount path, not the host path
    assert str(tmp_path) not in command[command.index("-w") :]  # host path only in the -v mount
    assert "--network" not in command  # the agent may reach its API
    assert option_value(command, "-e") == "ANTHROPIC_API_KEY"
    image_at = command.index("harness/devcontainer:latest")
    assert command[image_at + 1 : image_at + 3] == ["claude", "-p"]
    assert "--disallowedTools" in command  # defence in depth
    assert "--allowedTools" in command


def test_the_host_mode_argv_is_unchanged_and_has_no_docker(tmp_path: Path) -> None:
    runner = Runner()
    adapter, sandbox = adapter_for(tmp_path, runner, in_container=False)

    adapter.run(tmp_path, "do it", sandbox)

    command = runner.commands[0]
    assert command[:2] == ["claude", "-p"] and "do it" not in command
    assert "docker" not in command and "-e" not in command
    assert runner.cwds[0] == tmp_path
    assert command == [
        "claude",
        "-p",
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        "Read,Edit,Write,Bash,Glob,Grep",
        "--disallowedTools",
        ",".join(
            [
                "Bash(rm -rf /*)",
                "Bash(rm -rf /)",
                "Bash(rm -rf ~*)",
                "Bash(sudo:*)",
                "Bash(cd /)",
                "Bash(> /dev/sda)",
                "Bash(curl * | sh)",
                "Bash(curl * | bash)",
            ]
        ),
        "--model",
        "claude-sonnet-4-6",
        "--output-format",
        "json",
    ]


def test_inspect_and_review_also_run_in_the_container_read_only(tmp_path: Path) -> None:
    runner = Runner()
    adapter, _sandbox = adapter_for(tmp_path, runner, in_container=True)

    adapter.inspect("look around")
    adapter.review("T-1", [], "criteria", "ok", "review it")

    for command in runner.commands:
        assert command[:2] == ["docker", "run"]
        assert option_value(command, "--allowedTools") == "Read,Glob,Grep"
        assert "Edit" not in option_value(command, "--allowedTools")
        assert option_value(command, "-w") == "/workspace"


def test_the_credential_value_never_reaches_the_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    runner = Runner()
    adapter, sandbox = adapter_for(tmp_path, runner, in_container=True)

    adapter.run(tmp_path, "do it", sandbox)

    assert all(SECRET not in part for part in runner.commands[0])


def test_the_passthrough_names_are_configurable(tmp_path: Path) -> None:
    runner = Runner()
    adapter, sandbox = adapter_for(
        tmp_path, runner, in_container=True, passthrough=["A_KEY", "B_TOKEN"]
    )
    adapter.run(tmp_path, "x", sandbox)
    command = runner.commands[0]
    assert [command[i + 1] for i, part in enumerate(command) if part == "-e"] == [
        "A_KEY",
        "B_TOKEN",
    ]


def test_in_container_mode_needs_a_sandbox() -> None:
    with pytest.raises(AdapterError, match="sandbox"):
        ClaudeCodeAdapter(
            project_root=Path("."),
            implement_model="m",
            review_model="m",
            agent_in_container=True,
        )


def test_the_in_container_agent_refuses_a_workdir_other_than_the_project_root(
    tmp_path: Path,
) -> None:
    (tmp_path / "sub").mkdir()
    runner = Runner()
    adapter, sandbox = adapter_for(tmp_path, runner, in_container=True)
    with pytest.raises(AdapterError, match="project root"):
        adapter.run(tmp_path / "sub", "x", sandbox)
    assert runner.commands == []


def test_a_docker_timeout_surfaces_as_an_adapter_error(tmp_path: Path) -> None:
    def hangs(command: list[str], cwd: Path, _stdin: str) -> "subprocess.CompletedProcess[str]":
        raise subprocess.TimeoutExpired(command, 1.0)

    sandbox = Sandbox(root=tmp_path)
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="m",
        review_model="m",
        process_runner=hangs,
        sandbox=sandbox,
        agent_in_container=True,
        command_timeout_s=1.0,
    )
    with pytest.raises(AdapterError, match="timed out after 1.0s"):
        adapter.run(tmp_path, "x", sandbox)


# -- config, wiring, status ------------------------------------------------


def test_sandbox_config_defaults() -> None:
    config = SandboxConfig()
    assert config.agent_network == ["api.anthropic.com"]
    assert config.agent_in_container is False
    assert config.agent_env_passthrough == ["ANTHROPIC_API_KEY"]
    assert config.network == []  # tests stay offline


def test_build_orchestrator_wires_the_agent_sandbox_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stub_route(_route: ModelRoute) -> object:
        return object()

    monkeypatch.setattr(cli_module, "_from_route", stub_route)
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "x")
    folder.write_text(
        folder.harness_config_yaml,
        VALID_CONFIG
        + "\nsandbox:\n  agent_in_container: true\n  agent_network: [api.example.com]\n"
        "  agent_env_passthrough: [MY_KEY]\n",
    )
    config = load_config(folder.harness_config_yaml)

    built = cli_module.build_orchestrator(folder, config, FrozenClock(FIXED))

    adapter = built.coding_adapter
    assert isinstance(adapter, ClaudeCodeAdapter)
    assert adapter.agent_in_container is True
    assert adapter.agent_env_passthrough == ["MY_KEY"]
    assert adapter.sandbox is built.sandbox
    assert built.sandbox.agent_network == ["api.example.com"]


def test_status_prints_the_sandbox_mode(tmp_path: Path) -> None:
    seed_project(tmp_path)
    result = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Sandbox: tests offline; agent on the host (deny-list only)" in result.stdout

    folder = ProjectFolder(tmp_path)
    folder.write_text(
        folder.harness_config_yaml, VALID_CONFIG + "\nsandbox:\n  agent_in_container: true\n"
    )
    result = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Sandbox: tests offline; agent in container (api.anthropic.com)" in result.stdout
