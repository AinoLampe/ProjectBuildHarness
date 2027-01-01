"""ClaudeCodeTextAdapter must pass the shared TextStageAdapter contract
(PBH-12), exercised against a fake process runner — no real `claude`."""

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from harness.adapters.claude_cli import UsageLimitReached
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.adapters.text import TextStageAdapter
from harness.core.errors import AdapterError
from tests.contract.text_contract import TextAdapterContract


def envelope(**overrides: object) -> str:
    body: dict[str, object] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "fake response",
        "stop_reason": "end_turn",
        "total_cost_usd": 0.0123,
        "usage": {"input_tokens": 7, "output_tokens": 11},
    }
    body.update(overrides)
    return json.dumps(body)


def completed(
    stdout: str = "", stderr: str = "", code: int = 0
) -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


class FakeRunner:
    """Replays queued outcomes (CompletedProcess or an exception to raise)."""

    def __init__(self, *outcomes: "subprocess.CompletedProcess[str] | Exception") -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[list[str], Path, str, dict[str, str]]] = []
        self.cwd_existed: list[bool] = []

    def __call__(
        self, command: list[str], cwd: Path, stdin: str, env: Mapping[str, str]
    ) -> "subprocess.CompletedProcess[str]":
        self.calls.append((command, cwd, stdin, dict(env)))
        self.cwd_existed.append(cwd.is_dir() and not any(cwd.iterdir()))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make(
    runner: FakeRunner, sleeps: list[float] | None = None, **kwargs: object
) -> ClaudeCodeTextAdapter:
    return ClaudeCodeTextAdapter(
        "opus",
        process_runner=runner,
        sleep=(sleeps if sleeps is not None else []).append,
        environ={"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-secret", "HOME": "/h"},
        **kwargs,  # pyright: ignore[reportArgumentType]
    )


class TestClaudeCodeTextAdapterContract(TextAdapterContract):
    def make_adapter(self) -> TextStageAdapter:
        return make(FakeRunner(completed(envelope())))

    def make_failing_adapter(self) -> TextStageAdapter:
        return make(FakeRunner(completed(envelope(is_error=True, result="boom"), code=1)))


def test_maps_envelope_to_text_usage_and_cost() -> None:
    result = make(FakeRunner(completed(envelope()))).generate("hello", {})
    assert result.text == "fake response"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (7, 11)
    assert result.cost_usd == pytest.approx(0.0123)


def test_prompt_and_files_go_via_stdin_not_argv() -> None:
    runner = FakeRunner(completed(envelope()))
    make(runner).generate("write the concept", {"requirements.md": "build a thing"})
    command, _cwd, stdin, _env = runner.calls[0]
    assert "--- requirements.md ---\nbuild a thing" in stdin
    assert stdin.endswith("write the concept")
    assert stdin.index("requirements.md") < stdin.index("write the concept")
    assert not any("build a thing" in part or "write the concept" in part for part in command)


def test_prompt_without_files_is_sent_unchanged() -> None:
    runner = FakeRunner(completed(envelope()))
    make(runner).generate("just this", {})
    assert runner.calls[0][2] == "just this"


def test_command_disables_tools_sessions_and_ambient_settings() -> None:
    runner = FakeRunner(completed(envelope()))
    make(runner).generate("hi", {})
    command = runner.calls[0][0]
    assert command[:2] == ["claude", "-p"]
    assert command[command.index("--model") + 1] == "opus"
    assert command[command.index("--output-format") + 1] == "json"
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--setting-sources") + 1] == ""
    for flag in ("--no-session-persistence", "--disable-slash-commands", "--strict-mcp-config"):
        assert flag in command


def test_runs_in_a_fresh_empty_temp_cwd_that_is_removed_afterwards() -> None:
    runner = FakeRunner(completed(envelope()))
    make(runner).generate("hi", {})
    cwd = runner.calls[0][1]
    assert runner.cwd_existed == [True]
    assert not cwd.exists()


def test_environment_has_no_api_credentials_and_carries_max_tokens() -> None:
    runner = FakeRunner(completed(envelope()))
    make(runner, max_tokens=1234).generate("hi", {})
    env = runner.calls[0][3]
    assert "ANTHROPIC_API_KEY" not in env
    assert env["HOME"] == "/h"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "1234"


def test_truncated_response_is_never_returned_as_complete() -> None:
    runner = FakeRunner(completed(envelope(stop_reason="max_tokens", result="cut off mid-")))
    with pytest.raises(AdapterError, match="truncated"):
        make(runner).generate("long", {})


def test_truncation_reported_as_error_subtype_is_also_detected() -> None:
    runner = FakeRunner(
        completed(envelope(subtype="error_max_output_tokens", is_error=True, result=""), code=1)
    )
    with pytest.raises(AdapterError, match="truncated"):
        make(runner).generate("long", {})


def test_error_envelope_raises_adapter_error_without_retry() -> None:
    runner = FakeRunner(completed(envelope(is_error=True, result="bad request"), code=1))
    sleeps: list[float] = []
    with pytest.raises(AdapterError, match="bad request"):
        make(runner, sleeps).generate("hi", {})
    assert len(runner.calls) == 1
    assert sleeps == []


def test_non_json_output_is_retried_then_succeeds() -> None:
    runner = FakeRunner(completed("garbage"), completed(envelope()))
    sleeps: list[float] = []
    assert make(runner, sleeps).generate("hi", {}).text == "fake response"
    assert len(runner.calls) == 2
    assert len(sleeps) == 1


def test_timeout_is_retried_and_exhaustion_raises_adapter_error() -> None:
    runner = FakeRunner(subprocess.TimeoutExpired("claude", 1))
    sleeps: list[float] = []
    with pytest.raises(AdapterError, match="3 attempts"):
        make(runner, sleeps).generate("hi", {})
    assert len(runner.calls) == 3
    assert len(sleeps) == 2


def test_nonzero_exit_without_envelope_is_transient() -> None:
    runner = FakeRunner(completed("", stderr="segfault", code=139))
    with pytest.raises(AdapterError, match="exit 139"):
        make(runner).generate("hi", {})
    assert len(runner.calls) == 3


def test_missing_binary_is_an_immediate_adapter_error() -> None:
    runner = FakeRunner(FileNotFoundError("claude"))
    with pytest.raises(AdapterError, match="failed to invoke"):
        make(runner).generate("hi", {})
    assert len(runner.calls) == 1


def test_short_rate_limit_is_retried_with_backoff_then_succeeds() -> None:
    limited = completed(envelope(is_error=True, result="API Error: 429 rate_limit_error"), code=1)
    runner = FakeRunner(limited, limited, completed(envelope()))
    sleeps: list[float] = []
    assert make(runner, sleeps).generate("hi", {}).text == "fake response"
    assert len(runner.calls) == 3
    assert sleeps[1] > sleeps[0] > 0


def test_persistent_rate_limit_raises_usage_limit_reached() -> None:
    limited = completed(envelope(is_error=True, result="API Error: 429 rate_limit_error"), code=1)
    runner = FakeRunner(limited)
    with pytest.raises(UsageLimitReached) as info:
        make(runner).generate("hi", {})
    assert info.value.kind == "rate"
    assert len(runner.calls) == 4  # first try + 3 retries


def test_usage_limit_is_not_retried_and_carries_reset_time() -> None:
    limited = completed(
        envelope(is_error=True, result="Claude AI usage limit reached|1767225600"), code=1
    )
    runner = FakeRunner(limited)
    with pytest.raises(UsageLimitReached) as info:
        make(runner).generate("hi", {})
    assert info.value.kind == "usage"
    assert info.value.resets_at == "2026-01-01T00:00+00:00"
    assert len(runner.calls) == 1


def test_usage_limit_in_stderr_of_a_non_json_failure() -> None:
    runner = FakeRunner(completed("", stderr="5-hour limit reached ∙ resets 3pm", code=1))
    with pytest.raises(UsageLimitReached) as info:
        make(runner).generate("hi", {})
    assert info.value.resets_at == "3pm"


def test_text_mentioning_limits_in_a_successful_answer_is_not_a_limit() -> None:
    body = envelope(result="Design for rate limit handling and usage limit reached states")
    assert "rate limit" in make(FakeRunner(completed(body))).generate("hi", {}).text


def test_missing_result_and_usage_default_safely() -> None:
    adapter = make(FakeRunner(completed(json.dumps({"is_error": False, "subtype": "success"}))))
    result = adapter.generate("hi", {})
    assert result.text == ""
    assert (result.usage.input_tokens, result.usage.output_tokens) == (0, 0)


def test_default_runner_passes_stdin_cwd_and_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> "subprocess.CompletedProcess[str]":
        seen.update(kwargs)
        return completed(envelope())

    monkeypatch.setattr("harness.adapters.claude_code_text.run_process", fake_run)
    adapter = ClaudeCodeTextAdapter("opus", environ={"ANTHROPIC_API_KEY": "k", "X": "1"})
    adapter.generate("hello", {})
    assert seen["input"] == "hello"
    assert seen["timeout"] == 1800.0
    env = seen["env"]
    assert isinstance(env, dict)
    assert "ANTHROPIC_API_KEY" not in env
    assert env["X"] == "1"


def test_environment_disables_claude_md_memory() -> None:
    runner = FakeRunner(completed(envelope()))
    make(runner).generate("hi", {})
    assert runner.calls[0][3]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"


def test_envelope_without_stop_reason_at_the_output_ceiling_is_treated_as_truncated() -> None:
    body = json.dumps(
        {"is_error": False, "result": "cut", "usage": {"input_tokens": 1, "output_tokens": 50}}
    )
    with pytest.raises(AdapterError, match="truncated"):
        make(FakeRunner(completed(body)), max_tokens=50).generate("hi", {})


def test_explicit_end_turn_at_the_ceiling_is_complete() -> None:
    body = envelope(usage={"input_tokens": 1, "output_tokens": 50})
    assert make(FakeRunner(completed(body)), max_tokens=50).generate("hi", {}).text


@pytest.mark.parametrize("reason", ["API Error: 503 service unavailable", "Connection error"])
def test_server_and_connection_error_envelopes_are_retried(reason: str) -> None:
    runner = FakeRunner(completed(envelope(is_error=True, result=reason), code=1))
    with pytest.raises(AdapterError, match="3 attempts"):
        make(runner).generate("hi", {})
    assert len(runner.calls) == 3
