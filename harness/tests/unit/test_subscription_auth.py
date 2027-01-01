"""Subscription authentication (PBH-13): API credentials never reach a
`claude` subprocess, the preflight fails early with an instruction, and the
container only ever sees the OAuth token's *name*."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.claude_cli import (
    API_CREDENTIAL_ENV_VARS,
    LoginStatus,
    preflight_subscription,
    scrubbed_env,
)
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.cli import app
from harness.config import HarnessConfig, load_config
from harness.core.errors import AdapterError
from harness.sandbox import Sandbox
from tests.fakes.projects import seed_project

SUBSCRIPTION_CONFIG = """
project:
  name: test-project
  root: .
  requirements: requirements.md
runtime:
  backend: claude_subscription
models:
  concept:    { model: opus }
  guidelines: { model: sonnet }
  tickets:    { model: opus }
  implement:  { agent: claude-code, model: sonnet }
  review:     { agent: claude-code, model: opus }
"""


def done(stdout: str = "", stderr: str = "", code: int = 0) -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


def status_json(**overrides: object) -> str:
    body: dict[str, object] = {"loggedIn": True, "authMethod": "claude.ai"}
    body.update(overrides)
    return json.dumps(body)


class ScriptedCli:
    """A fake `claude` for the preflight: maps the subcommand to an outcome."""

    def __init__(self, version: object = "2.1.5 (Claude Code)\n", status: object = None) -> None:
        self.version = version
        self.status = status if status is not None else done(status_json())
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> "subprocess.CompletedProcess[str]":
        self.commands.append(command)
        outcome = self.status if command[1:] == ["auth", "status"] else self.version
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, str):
            return done(outcome)
        assert isinstance(outcome, subprocess.CompletedProcess)
        return outcome  # pyright: ignore[reportUnknownVariableType]


# -- environment scrubbing ---------------------------------------------------


def test_scrubbed_env_removes_every_api_credential_and_keeps_the_rest() -> None:
    source = {name: "secret" for name in API_CREDENTIAL_ENV_VARS}
    source.update({"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "oauth"})
    result = scrubbed_env(source)
    assert result == {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "oauth"}
    assert "ANTHROPIC_API_KEY" in API_CREDENTIAL_ENV_VARS


def test_scrubbed_env_defaults_to_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    monkeypatch.setenv("PBH_MARKER", "1")
    result = scrubbed_env()
    assert "ANTHROPIC_API_KEY" not in result
    assert result["PBH_MARKER"] == "1"


def _capture_subprocess_env(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    envs: list[object] = []

    def fake_run(command: list[str], **kwargs: object) -> "subprocess.CompletedProcess[str]":
        envs.append(kwargs.get("env"))
        return done(json.dumps({"is_error": False, "result": "ok", "usage": {}}))

    monkeypatch.setattr("harness.adapters.claude_code.run_process", fake_run)
    monkeypatch.setattr("harness.adapters.claude_code_text.run_process", fake_run)
    monkeypatch.setattr(subprocess, "run", fake_run)
    return envs


def test_subscription_adapter_runs_claude_without_the_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    envs = _capture_subprocess_env(monkeypatch)
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="sonnet",
        review_model="opus",
        subscription=True,
    )
    adapter.run(tmp_path, "do it", Sandbox(root=tmp_path))
    adapter.inspect("look")
    assert len(envs) == 2
    for env in envs:
        assert isinstance(env, dict)
        assert "ANTHROPIC_API_KEY" not in env


def test_api_adapter_keeps_the_inherited_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envs = _capture_subprocess_env(monkeypatch)
    adapter = ClaudeCodeAdapter(project_root=tmp_path, implement_model="m", review_model="m")
    adapter.inspect("look")
    assert envs == [None]  # unchanged behaviour: subprocess inherits as before


def test_container_argv_has_only_the_token_name_never_its_value(tmp_path: Path) -> None:
    secret = "sk-ant-oat01-SECRET"
    commands: list[list[str]] = []

    def runner(command: list[str], cwd: Path, _stdin: str) -> "subprocess.CompletedProcess[str]":
        commands.append(command)
        return done(json.dumps({"is_error": False, "result": "ok", "usage": {}}))

    sandbox = Sandbox(root=tmp_path, container_image="img")
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="sonnet",
        review_model="opus",
        process_runner=runner,
        sandbox=sandbox,
        agent_in_container=True,
        agent_env_passthrough=["CLAUDE_CODE_OAUTH_TOKEN"],
        subscription=True,
    )
    adapter.run(tmp_path, "do it", sandbox)
    command = commands[0]
    assert command[command.index("-e") + 1] == "CLAUDE_CODE_OAUTH_TOKEN"
    assert secret not in " ".join(command)
    assert "ANTHROPIC_API_KEY" not in command


def test_config_derives_the_oauth_token_passthrough_for_the_container(tmp_path: Path) -> None:
    path = tmp_path / "harness.config.yaml"
    path.write_text(SUBSCRIPTION_CONFIG + "sandbox:\n  agent_in_container: true\n")
    config = load_config(path)
    assert config.agent_env_passthrough == ["CLAUDE_CODE_OAUTH_TOKEN"]


# -- preflight ---------------------------------------------------------------


def test_preflight_succeeds_for_a_logged_in_subscription() -> None:
    cli = ScriptedCli()
    assert preflight_subscription(cli) == LoginStatus(version="2.1.5", auth_method="claude.ai")
    assert cli.commands == [["claude", "--version"], ["claude", "auth", "status"]]


def test_preflight_accepts_an_oauth_token_login() -> None:
    cli = ScriptedCli(status=done(status_json(authMethod="oauth_token")))
    assert preflight_subscription(cli).auth_method == "oauth_token"


def test_preflight_reports_a_missing_claude_binary() -> None:
    with pytest.raises(AdapterError, match="not installed"):
        preflight_subscription(ScriptedCli(version=FileNotFoundError("claude")))


def test_preflight_reports_other_os_errors_and_timeouts() -> None:
    with pytest.raises(AdapterError, match="could not run"):
        preflight_subscription(ScriptedCli(version=PermissionError("denied")))
    with pytest.raises(AdapterError, match="timed out"):
        preflight_subscription(ScriptedCli(status=subprocess.TimeoutExpired("claude", 60)))


def test_preflight_rejects_an_unreadable_version() -> None:
    with pytest.raises(AdapterError, match="no version"):
        preflight_subscription(ScriptedCli(version="garbage"))
    with pytest.raises(AdapterError, match="no version"):
        preflight_subscription(ScriptedCli(version=done("2.1.5", stderr="boom", code=1)))


def test_preflight_rejects_an_unsupported_old_version() -> None:
    with pytest.raises(AdapterError, match="too old"):
        preflight_subscription(ScriptedCli(version="1.0.88 (Claude Code)"))


def test_preflight_tells_the_user_to_log_in() -> None:
    cli = ScriptedCli(status=done(status_json(loggedIn=False)))
    with pytest.raises(AdapterError, match="claude login.*setup-token"):
        preflight_subscription(cli)


def test_preflight_rejects_unparseable_status() -> None:
    with pytest.raises(AdapterError, match="login status"):
        preflight_subscription(ScriptedCli(status=done("not json")))
    with pytest.raises(AdapterError, match="login status"):
        preflight_subscription(ScriptedCli(status=done("[1]")))


def test_preflight_rejects_api_key_authentication() -> None:
    cli = ScriptedCli(status=done(status_json(authMethod="api_key")))
    with pytest.raises(AdapterError, match="API key"):
        preflight_subscription(cli)


def test_default_preflight_runner_scrubs_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    seen: list[object] = []

    def fake_run(command: list[str], **kwargs: object) -> "subprocess.CompletedProcess[str]":
        seen.append(kwargs["env"])
        return done("2.1.5\n" if command[1] == "--version" else status_json())

    monkeypatch.setattr("harness.adapters.claude_cli.run_process", fake_run)
    preflight_subscription()
    assert len(seen) == 2
    assert all(isinstance(e, dict) and "ANTHROPIC_API_KEY" not in e for e in seen)


# -- CLI wiring --------------------------------------------------------------


def _config(tmp_path: Path, extra: str = "") -> HarnessConfig:
    path = tmp_path / "harness.config.yaml"
    path.write_text(SUBSCRIPTION_CONFIG + extra)
    return load_config(path)


def test_preflight_backend_is_a_noop_for_the_api_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise AssertionError("must not be called")

    monkeypatch.setattr(cli_module, "preflight_subscription", boom)
    seed_project(tmp_path)
    config = load_config(tmp_path / "harness.config.yaml")
    cli_module.preflight_backend(config)


def test_preflight_backend_exits_with_the_instruction_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail() -> LoginStatus:
        raise AdapterError("claude is not logged in — run `claude login`")

    monkeypatch.setattr(cli_module, "preflight_subscription", fail)
    import typer

    with pytest.raises(typer.Exit) as info:
        cli_module.preflight_backend(_config(tmp_path))
    assert info.value.exit_code == 1
    assert "claude login" in capsys.readouterr().err


def test_preflight_backend_requires_the_token_for_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_module, "preflight_subscription", lambda: LoginStatus("2.1.5", "x"))
    config = _config(tmp_path, "sandbox:\n  agent_in_container: true\n")
    import typer

    with pytest.raises(typer.Exit):
        cli_module.preflight_backend(config, {})
    assert "CLAUDE_CODE_OAUTH_TOKEN" in capsys.readouterr().err
    cli_module.preflight_backend(config, {"CLAUDE_CODE_OAUTH_TOKEN": "tok"})  # passes


def test_run_command_aborts_before_building_when_preflight_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_project(tmp_path)
    (tmp_path / "harness.config.yaml").write_text(SUBSCRIPTION_CONFIG)

    def fail() -> LoginStatus:
        raise AdapterError("claude is not logged in")

    def must_not_build(*_args: object) -> None:
        raise AssertionError("orchestrator must not be built")

    monkeypatch.setattr(cli_module, "preflight_subscription", fail)
    monkeypatch.setattr(cli_module, "build_orchestrator", must_not_build)
    for command in ("run", "survey"):
        result = CliRunner().invoke(app, [command, "--project", str(tmp_path)])
        assert result.exit_code == 1
        assert "Preflight failed" in result.output
