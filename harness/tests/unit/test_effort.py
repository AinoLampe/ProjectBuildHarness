"""A configured reasoning effort reaches the model call of its stage (PBH-20)."""

import json
import subprocess
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from harness.adapters.anthropic_text import AnthropicTextAdapter
from harness.adapters.claude_cli import EFFORT_ENV_VAR, require_effort_support
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.cli import app, build_orchestrator
from harness.config import HarnessConfig, validate_config
from harness.core.clock import FrozenClock
from harness.core.errors import AdapterError, PreflightFailed
from harness.folder import ProjectFolder
from harness.journal import RunLogEntry, append_run_log
from harness.sandbox import Sandbox
from harness.setup_run import preflight_effort
from tests.fakes.projects import seed_project

NOW = datetime(2026, 12, 28, tzinfo=UTC)


def data(backend: str = "api", **efforts: str) -> dict[str, Any]:
    stages = ("concept", "guidelines", "tickets", "implement", "review", "survey", "requirements")
    models: dict[str, Any] = {}
    for stage in stages:
        route: dict[str, str] = {"model": "claude-opus-5-6"}
        if stage in ("implement", "review", "survey"):
            route["agent"] = "claude-code"
        elif backend == "api":
            route["provider"] = "anthropic"
        if stage in efforts:
            route["effort"] = efforts[stage]
        models[stage] = route
    return {
        "project": {"name": "p", "root": ".", "requirements": "requirements.md"},
        "runtime": {"backend": backend},
        "models": models,
    }


def config_of(tmp_path: Path, raw: dict[str, Any]) -> HarnessConfig:
    config, issues = validate_config(raw, tmp_path)
    assert config is not None, issues
    return config


@pytest.mark.parametrize(
    ("stage", "model", "effort"),
    [
        ("concept", "claude-sonnet-4-6", "xhigh"),
        ("review", "claude-haiku-4-5", "low"),
        ("survey", "claude-opus-4-6", "xhigh"),
        ("tickets", "claude-opus-5-6", "enormous"),
    ],
)
def test_an_invalid_or_unsupported_level_names_the_field(
    tmp_path: Path, stage: str, model: str, effort: str
) -> None:
    raw = data(**{stage: effort})
    raw["models"][stage]["model"] = model

    config, issues = validate_config(raw, tmp_path)

    assert config is None
    assert [issue.field for issue in issues] == [f"models.{stage}.effort"]


def test_an_unknown_model_is_not_checked(tmp_path: Path) -> None:
    raw = data("claude_subscription", concept="xhigh")
    raw["models"]["concept"]["model"] = "opus"

    assert config_of(tmp_path, raw).models.concept.effort == "xhigh"


class FakeClient:
    """Records the arguments of `messages.stream`."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    @contextmanager
    def stream(self, **arguments: Any) -> Generator[Any]:
        self.calls.append(arguments)
        usage = SimpleNamespace(input_tokens=1, output_tokens=1)
        answer = SimpleNamespace(content=[], usage=usage, stop_reason="end_turn")
        yield SimpleNamespace(get_final_message=lambda: answer)


@pytest.mark.parametrize("effort", [None, "high"])
def test_the_api_adapter_sends_output_config_only_when_set(effort: str | None) -> None:
    client = FakeClient()

    AnthropicTextAdapter(client, "claude-opus-5-6", effort=effort).generate("p", {})

    (sent,) = client.calls
    assert sent.get("output_config") == (None if effort is None else {"effort": effort})
    assert set(sent) - {"output_config"} == {"model", "max_tokens", "messages"}


def envelope() -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess(
        [], 0, json.dumps({"is_error": False, "result": "ok", "usage": {}}), ""
    )


@pytest.mark.parametrize("effort", [None, "max"])
def test_the_text_adapter_passes_effort_and_drops_the_override(effort: str | None) -> None:
    seen: list[tuple[list[str], Mapping[str, str]]] = []

    def runner(
        command: list[str], cwd: Path, stdin: str, env: Mapping[str, str]
    ) -> "subprocess.CompletedProcess[str]":
        seen.append((command, env))
        return envelope()

    ClaudeCodeTextAdapter(
        "opus", process_runner=runner, environ={EFFORT_ENV_VAR: "low"}, effort=effort
    ).generate("p", {})

    ((command, env),) = seen
    if effort is None:
        assert "--effort" not in command
        assert env[EFFORT_ENV_VAR] == "low"
    else:
        assert command[command.index("--effort") + 1] == effort
        assert EFFORT_ENV_VAR not in env


def agent_commands(tmp_path: Path, adapter: ClaudeCodeAdapter) -> list[list[str]]:
    seen: list[list[str]] = []

    def runner(command: list[str], cwd: Path, stdin: str) -> "subprocess.CompletedProcess[str]":
        seen.append(command)
        return envelope()

    adapter.process_runner = runner
    adapter.run(tmp_path, "p", Sandbox(root=tmp_path))
    adapter.inspect("p")
    return seen


def test_the_agent_commands_are_unchanged_without_effort(tmp_path: Path) -> None:
    commands = agent_commands(tmp_path, ClaudeCodeAdapter(tmp_path, "sonnet", "opus"))

    assert not any("--effort" in command for command in commands)


def test_implement_and_review_get_their_own_effort(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(
        tmp_path, "sonnet", "opus", implement_effort="medium", review_effort="max"
    )

    implement, review = agent_commands(tmp_path, adapter)

    assert implement[implement.index("--effort") + 1] == "medium"
    assert review[review.index("--effort") + 1] == "max"


@pytest.mark.parametrize(("flags", "kept"), [(["--effort", "low"], False), ([], True)])
def test_the_default_runner_drops_the_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], kept: bool
) -> None:
    seen: list[Mapping[str, str] | None] = []

    def fake_run(command: list[str], **options: Any) -> "subprocess.CompletedProcess[str]":
        seen.append(options["env"])
        return envelope()

    monkeypatch.setattr("harness.adapters.claude_code.run_process", fake_run)
    monkeypatch.setenv(EFFORT_ENV_VAR, "high")
    runner = ClaudeCodeAdapter(tmp_path, "a", "b").process_runner
    assert runner is not None

    runner(["claude", *flags], tmp_path, "p")

    (env,) = seen
    assert env is None if kept else env is not None and EFFORT_ENV_VAR not in env


@pytest.mark.parametrize("backend", ["api", "claude_subscription"])
def test_build_orchestrator_wires_every_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    raw = data(
        backend,
        concept="low",
        guidelines="medium",
        tickets="high",
        requirements="xhigh",
        implement="low",
        review="max",
        survey="medium",
    )
    built = build_orchestrator(ProjectFolder(tmp_path), config_of(tmp_path, raw), FrozenClock(NOW))

    efforts = [
        getattr(adapter, "_effort")  # noqa: B009 -- private on purpose
        for adapter in (
            built.concept_adapter,
            built.guidelines_adapter,
            built.tickets_adapter,
            built.requirements_adapter,
        )
    ]
    assert efforts == ["low", "medium", "high", "xhigh"]
    coding = built.coding_adapter
    assert isinstance(coding, ClaudeCodeAdapter)
    assert (coding.implement_effort, coding.review_effort) == ("low", "max")
    inspector = built.inspector_adapter
    assert isinstance(inspector, ClaudeCodeAdapter)
    assert inspector.review_effort == "medium"


def help_runner(
    text: str, code: int = 0
) -> Callable[[list[str]], "subprocess.CompletedProcess[str]"]:
    def run(command: list[str]) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(command, code, text, "")

    return run


def test_a_claude_without_effort_is_refused() -> None:
    require_effort_support(help_runner("  --effort <level>"))
    with pytest.raises(AdapterError, match="does not support"):
        require_effort_support(help_runner("  --model <m>"))
    with pytest.raises(AdapterError):
        require_effort_support(help_runner("--effort", code=1))


@pytest.mark.parametrize(
    ("backend", "efforts", "in_container", "asked"),
    [
        ("api", {}, False, 0),
        ("api", {"concept": "low"}, False, 0),
        ("api", {"review": "low"}, False, 1),
        ("claude_subscription", {"concept": "low"}, False, 1),
        ("api", {"implement": "low"}, True, 1),
        ("claude_subscription", {"concept": "low", "survey": "low"}, True, 2),
    ],
)
def test_the_preflight_asks_only_the_claude_that_gets_the_option(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    efforts: dict[str, str],
    in_container: bool,
    asked: int,
) -> None:
    calls: list[list[str] | None] = []

    def record(command: list[str] | None = None) -> None:
        calls.append(command)

    monkeypatch.setattr("harness.setup_run.require_effort_support", record)
    raw = data(backend, **efforts)
    raw["sandbox"] = {"agent_in_container": in_container}

    preflight_effort(ProjectFolder(tmp_path), config_of(tmp_path, raw))

    assert len(calls) == asked


def test_a_failed_effort_preflight_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(command: list[str] | None = None) -> None:
        raise AdapterError("too old")

    monkeypatch.setattr("harness.setup_run.require_effort_support", refuse)

    with pytest.raises(PreflightFailed, match="too old"):
        preflight_effort(ProjectFolder(tmp_path), config_of(tmp_path, data(review="low")))


@pytest.mark.parametrize("command", ["run", "survey"])
def test_a_command_ends_on_a_failed_effort_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    def refuse(command: list[str] | None = None) -> None:
        raise AdapterError("too old")

    monkeypatch.setattr("harness.setup_run.require_effort_support", refuse)

    def passes(*_args: object) -> None:
        return None

    monkeypatch.setattr("harness.setup_run.preflight_sandbox", passes)
    seed_project(tmp_path)
    (tmp_path / "harness.config.yaml").write_text(
        yaml.safe_dump(data(review="low")), encoding="utf-8"
    )

    result = CliRunner().invoke(app, [command, "--project", str(tmp_path)])

    assert result.exit_code == 1, result.output
    assert "Preflight failed: too old" in result.output


def test_harness_log_shows_the_effort(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    for effort in ("high", None):
        append_run_log(
            folder,
            RunLogEntry(
                timestamp=NOW,
                stage="concept",
                provider_or_agent="anthropic",
                model="m",
                prompt_template="t",
                prompt_version="1",
                input_tokens=1,
                output_tokens=1,
                estimated_cost_usd=0.0,
                wall_time_s=0.0,
                effort=effort,
            ),
        )

    output = CliRunner().invoke(app, ["log", "--project", str(tmp_path)]).output

    assert output.count("effort=high") == 1
    assert output.count("effort=") == 1
