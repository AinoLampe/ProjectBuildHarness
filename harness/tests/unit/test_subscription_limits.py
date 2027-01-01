"""Budget accounting and usage-limit handling in subscription mode (PBH-15)."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.claude_cli import UsageLimitReached, detect_usage_limit
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.text import GenerationResult
from harness.budget import BudgetGuard
from harness.cli import app
from harness.core.errors import AdapterError, AgentCallFailed, BudgetExceeded
from harness.journal import RunLogEntry, append_run_log, read_decisions, read_progress, read_run_log
from harness.orchestrator import OrchestratorResult
from harness.sandbox import Sandbox
from tests.fakes.configs import SUBSCRIPTION_CONFIG_YAML
from tests.fakes.pipeline import build_orchestrator
from tests.fakes.projects import seed_project
from tests.fakes.scripts import FIXED, text_script

# -- BudgetGuard: informational accounting -------------------------------------


def informational_guard() -> BudgetGuard:
    return BudgetGuard(max_usd_per_run=0.01, warn_at_usd=0.005, enforce=False)


def test_informational_guard_never_refuses_reserves_or_warns() -> None:
    guard = informational_guard()
    assert guard.enforcing is False
    guard.check_headroom("opus", est_input_tokens=10**9, max_output_tokens=10**9)
    guard.reserve("T-1", 10_000.0)
    assert guard.reserved_usd == 0.0
    direct = guard.record_direct_cost("implement.run", 5.0)
    assert (direct.cost_usd, direct.total_spent_usd, direct.warned) == (5.0, 5.0, False)
    assert guard.total_spent_usd == 5.0  # far over max_usd_per_run, still no BudgetExceeded


def test_informational_guard_prices_known_models_and_counts_unknown_aliases_as_zero() -> None:
    guard = informational_guard()
    unknown = guard.record_usage("opus", input_tokens=1_000_000, output_tokens=1_000_000)
    assert unknown.cost_usd == 0.0  # alias without a rate: no ConfigError
    known = guard.record_usage("claude-haiku-4-5", input_tokens=1_000_000, output_tokens=0)
    assert known.cost_usd == pytest.approx(1.0)
    assert guard.total_spent_usd == pytest.approx(1.0)
    assert known.warned is False


def test_enforcing_guard_is_unchanged() -> None:
    guard = BudgetGuard(max_usd_per_run=0.01, warn_at_usd=0.005)
    assert guard.enforcing is True
    with pytest.raises(BudgetExceeded):
        guard.record_direct_cost("x", 5.0)


# -- limit detection -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Claude AI usage limit reached|1767225600", "usage"),
        ("5-hour limit reached ∙ resets 3pm", "usage"),
        ("You've hit your weekly limit · resets Mon 9am", "usage"),
        ('API Error: 429 {"type":"rate_limit_error"}', "rate"),
        ("overloaded_error", "rate"),
        ("Too many requests", "rate"),
    ],
)
def test_detect_usage_limit_classifies_cli_output(text: str, kind: str) -> None:
    limit = detect_usage_limit(text)
    assert limit is not None
    assert limit.kind == kind
    assert isinstance(limit, AdapterError)


def test_detect_usage_limit_extracts_the_reset_time() -> None:
    epoch = detect_usage_limit("Claude AI usage limit reached|1767225600")
    assert epoch is not None
    assert epoch.resets_at == "2026-01-01T00:00+00:00"
    millis = detect_usage_limit("usage limit reached|1767225600000")
    assert millis is not None
    assert millis.resets_at == "2026-01-01T00:00+00:00"
    text = detect_usage_limit("5-hour limit reached ∙ resets 3pm")
    assert text is not None
    assert text.resets_at == "3pm"
    assert "resets 3pm" in str(text)
    none = detect_usage_limit("usage limit reached")
    assert none is not None
    assert none.resets_at is None


@pytest.mark.parametrize(
    "text",
    [
        "added a rate limiter to the API",
        "listening on port 4290",
        "memory limit reached in the container",
        "rate limiting middleware tests failed",
    ],
)
def test_detect_usage_limit_ignores_ordinary_failures_mentioning_limits(text: str) -> None:
    assert detect_usage_limit(text) is None


def test_detect_usage_limit_ignores_unrelated_and_empty_output() -> None:
    assert detect_usage_limit("") is None
    assert detect_usage_limit("   ", "") is None
    assert detect_usage_limit("tests failed: assertion error") is None


# -- ClaudeCodeAdapter -------------------------------------------------------------


def done(stdout: str, code: int = 0, stderr: str = "") -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


OK = json.dumps({"is_error": False, "result": "fine", "usage": {}})


def limited(text: str) -> str:
    return json.dumps({"is_error": True, "subtype": "error_during_execution", "result": text})


class Queue:
    def __init__(self, *outcomes: "subprocess.CompletedProcess[str]") -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(
        self, command: list[str], cwd: Path, _stdin: str
    ) -> "subprocess.CompletedProcess[str]":
        self.calls += 1
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


def agent(
    tmp_path: Path, queue: Queue, sleeps: list[float], *, subscription: bool = True
) -> ClaudeCodeAdapter:
    return ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="sonnet",
        review_model="opus",
        process_runner=queue,
        subscription=subscription,
        sleep=sleeps.append,
    )


def test_agent_retries_a_short_rate_limit_with_backoff_then_succeeds(tmp_path: Path) -> None:
    queue = Queue(done(limited("API Error: 429 rate_limit_error"), 1), done(OK))
    sleeps: list[float] = []
    result = agent(tmp_path, queue, sleeps).inspect("look")
    assert result.success is True
    assert queue.calls == 2
    assert len(sleeps) == 1 and sleeps[0] > 0


def test_agent_persistent_rate_limit_raises_usage_limit_after_bounded_retries(
    tmp_path: Path,
) -> None:
    queue = Queue(done(limited("overloaded_error"), 1))
    sleeps: list[float] = []
    with pytest.raises(UsageLimitReached) as info:
        agent(tmp_path, queue, sleeps).run(tmp_path, "do it", Sandbox(root=tmp_path))
    assert info.value.kind == "rate"
    assert queue.calls == 4
    assert len(sleeps) == 3 and sleeps == sorted(sleeps)


def test_agent_usage_limit_is_raised_immediately_with_the_reset_time(tmp_path: Path) -> None:
    queue = Queue(done(limited("Claude AI usage limit reached|1767225600"), 1))
    sleeps: list[float] = []
    with pytest.raises(UsageLimitReached) as info:
        agent(tmp_path, queue, sleeps).inspect("look")
    assert info.value.kind == "usage"
    assert info.value.resets_at == "2026-01-01T00:00+00:00"
    assert queue.calls == 1
    assert sleeps == []


def test_agent_detects_limits_in_stderr_of_a_non_json_failure(tmp_path: Path) -> None:
    queue = Queue(done("", 1, stderr="5-hour limit reached ∙ resets 3pm"))
    with pytest.raises(UsageLimitReached):
        agent(tmp_path, queue, []).inspect("look")


def test_agent_ordinary_failures_and_successes_are_not_limits(tmp_path: Path) -> None:
    ordinary = Queue(done(limited("tests failed"), 1))
    with pytest.raises(AgentCallFailed, match="tests failed"):
        agent(tmp_path, ordinary, []).inspect("look")
    assert ordinary.calls == 1
    chatty = json.dumps({"is_error": False, "result": "see rate limit docs", "usage": {}})
    assert agent(tmp_path, Queue(done(chatty)), []).inspect("look").success is True
    with pytest.raises(AdapterError, match="non-JSON"):
        agent(tmp_path, Queue(done("garbage")), []).inspect("look")


def test_api_mode_agent_does_not_interpret_limits(tmp_path: Path) -> None:
    queue = Queue(done(limited("Claude AI usage limit reached|1767225600"), 1))
    with pytest.raises(AgentCallFailed, match="usage limit reached"):
        agent(tmp_path, queue, [], subscription=False).inspect("look")
    assert queue.calls == 1


# -- orchestrator: informational budget, clean pause, resume ----------------------


def test_budget_is_not_enforced_in_subscription_mode_but_is_logged(tmp_path: Path) -> None:
    script: list[GenerationResult | Exception] = [
        GenerationResult(r.text, r.usage, cost_usd=0.5)
        for r in text_script()
        if isinstance(r, GenerationResult)
    ]
    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path,
        config_text=SUBSCRIPTION_CONFIG_YAML,
        max_usd_per_run=0.000001,  # would raise BudgetExceeded under the api backend
        text_script_override=script,
    )
    result = orchestrator.run()

    assert result.halted is False
    text_entries = [e for e in read_run_log(folder) if e.event is None and e.stage != "implement"]
    assert text_entries
    assert {e.provider_or_agent for e in text_entries} == {"claude-code"}
    assert all(e.estimated_cost_usd == 0.5 for e in text_entries)
    assert all(e.input_tokens == 10 for e in text_entries)
    assert not [e for e in read_run_log(folder) if e.event == "budget_warning"]


def with_limit_before_guidelines(limit: UsageLimitReached) -> list[GenerationResult | Exception]:
    script = text_script()
    script.insert(4, limit)  # brainstorm, concept, self-review, readiness | guidelines ...
    return script


def test_usage_limit_pauses_the_run_cleanly_and_resume_continues(tmp_path: Path) -> None:
    limit = UsageLimitReached("limit hit", kind="usage", resets_at="2026-01-01T05:00+00:00")
    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path,
        config_text=SUBSCRIPTION_CONFIG_YAML,
        text_script_override=with_limit_before_guidelines(limit),
    )

    paused = orchestrator.run()

    assert paused.halted is True
    assert paused.halt_reason == "usage_limit"
    assert paused.warnings == ["limit hit"]
    assert "concept" in paused.completed_stages
    assert "guidelines" not in paused.completed_stages
    assert folder.spec_concept_md.exists()  # finished work is kept
    assert not folder.spec_guidelines_md.exists()
    pause = [d for d in read_decisions(folder) if "limit reached" in d.conflict]
    assert len(pause) == 1
    assert "2026-01-01T05:00" in pause[0].resolution
    assert "harness run" in pause[0].resolution

    resumed = orchestrator.run()  # the limit has reset: same orchestrator, same folder

    assert resumed.halted is False
    assert folder.spec_guidelines_md.exists()
    assert {e.ticket for e in read_progress(folder)} == {
        "T-010",
        "E01::close",
        "__final_acceptance__",
    }


def test_rate_limit_without_reset_time_also_pauses(tmp_path: Path) -> None:
    limit = UsageLimitReached("rate limited", kind="rate")
    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path,
        config_text=SUBSCRIPTION_CONFIG_YAML,
        text_script_override=with_limit_before_guidelines(limit),
    )
    assert orchestrator.run().halt_reason == "usage_limit"
    pause = [d for d in read_decisions(folder) if "limit reached" in d.conflict]
    assert "reset time unknown" in pause[0].resolution


# -- CLI --------------------------------------------------------------------------


class StubOrchestrator:
    def __init__(self, result: OrchestratorResult) -> None:
        self._result = result

    def run(self) -> OrchestratorResult:
        return self._result


def test_run_command_reports_a_pause_with_its_own_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_project(tmp_path)
    result = OrchestratorResult(
        completed_stages=["requirements"],
        halted=True,
        halt_reason="usage_limit",
        warnings=["Claude subscription usage limit reached; resets 3pm"],
    )

    def build(*_args: object, **_kwargs: object) -> StubOrchestrator:
        return StubOrchestrator(result)

    monkeypatch.setattr(cli_module, "build_orchestrator", build)
    outcome = CliRunner().invoke(app, ["run", "--project", str(tmp_path)])
    assert outcome.exit_code == 6
    assert "Paused" in outcome.output
    assert "resets 3pm" in outcome.output
    assert "run --project" in outcome.output


def test_survey_command_pauses_with_exit_6_on_a_usage_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_project(tmp_path)

    class Limited:
        def rerun_survey(self) -> None:
            raise UsageLimitReached("limit hit; resets 3pm", kind="usage")

    def build(*_args: object, **_kwargs: object) -> Limited:
        return Limited()

    monkeypatch.setattr(cli_module, "build_orchestrator", build)
    outcome = CliRunner().invoke(app, ["survey", "--project", str(tmp_path)])
    assert outcome.exit_code == 6
    assert "resets 3pm" in outcome.output


def test_status_shows_usage_as_informational_in_subscription_mode(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    folder.write_text(
        folder.harness_config_yaml,
        (folder.read_text(folder.harness_config_yaml) or "")
        .replace("models:", "runtime:\n  backend: claude_subscription\nmodels:", 1)
        .replace("provider: anthropic, ", "")
        .replace("claude-opus-4-8", "opus")
        .replace("claude-sonnet-4-6", "sonnet"),
    )
    append_run_log(
        folder,
        RunLogEntry(
            timestamp=FIXED,
            stage="concept",
            provider_or_agent="claude-code",
            model="opus",
            prompt_template="t",
            prompt_version="v1",
            input_tokens=1,
            output_tokens=1,
            estimated_cost_usd=2.5,
            wall_time_s=1.0,
        ),
    )
    out = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Usage (all runs): $2.5000" in out.output
    assert "Spend:" not in out.output
