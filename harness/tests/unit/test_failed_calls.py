"""PBH-42: a failed Claude call stops the unit with its original message; it is
neither bad work nor a failed review."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.claude_code import ClaudeCodeAdapter, ReviewResult
from harness.adapters.coding import AgentResult
from harness.adapters.text import TokenUsage
from harness.cli import app
from harness.config import HarnessConfig
from harness.core.clock import Clock
from harness.core.errors import AgentCallFailed, EscalationRequired
from harness.folder import ProjectFolder
from harness.journal import latest_escalation_for, read_progress, read_rounds, read_run_log
from harness.orchestrator import OrchestratorResult
from harness.sandbox import Sandbox
from harness.stages.implement import FINAL_ACCEPTANCE_MARKER
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_orchestrator import StubOrchestrator
from tests.fakes.fake_reviewer import FakeReviewerAdapter, review_result
from tests.fakes.pipeline import build_orchestrator
from tests.fakes.projects import seed_project, setup_project
from tests.fakes.stages import make_stage

PASS = review_result(passed=True, reasons=[], usage=TokenUsage(0, 0))


def _done(stdout: str, code: int = 0, stderr: str = "") -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


def _error(text: str) -> "subprocess.CompletedProcess[str]":
    envelope = {"is_error": True, "subtype": "error_during_execution", "result": text}
    return _done(json.dumps(envelope), 1)


class Runner:
    def __init__(self, *outcomes: "subprocess.CompletedProcess[str]") -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(
        self, command: list[str], cwd: Path, _stdin: str
    ) -> "subprocess.CompletedProcess[str]":
        self.calls += 1
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


def _adapter(
    root: Path, runner: Runner, sleeps: list[float], *, subscription: bool = False
) -> ClaudeCodeAdapter:
    return ClaudeCodeAdapter(
        project_root=root,
        implement_model="sonnet",
        review_model="opus",
        process_runner=runner,
        subscription=subscription,
        sleep=sleeps.append,
    )


@pytest.mark.parametrize("call", ["run", "review"])
def test_an_invalid_key_fails_the_call_with_the_original_message(tmp_path: Path, call: str) -> None:
    runner = Runner(_error("Invalid API key · Please run /login"))
    adapter = _adapter(tmp_path, runner, [])

    with pytest.raises(AgentCallFailed, match="Invalid API key"):
        if call == "run":
            adapter.run(tmp_path, "do it", Sandbox(root=tmp_path))
        else:
            adapter.review("T-010", [], "", "", "review")

    assert runner.calls == 1


def test_a_failure_without_an_envelope_reports_stderr(tmp_path: Path) -> None:
    runner = Runner(_done("", 1, "claude: not logged in"))
    with pytest.raises(AgentCallFailed, match="not logged in"):
        _adapter(tmp_path, runner, []).review("T-010", [], "", "", "review")


def test_an_answer_that_is_not_valid_json_is_still_an_unparseable_review(tmp_path: Path) -> None:
    for stdout in ("garbage", json.dumps({"is_error": False, "result": "no ledger"})):
        result = _adapter(tmp_path, Runner(_done(stdout)), []).review("T", [], "", "", "p")
        assert [f.id for f in result.findings.findings] == ["F-RPT-1"]


@pytest.mark.parametrize("subscription", [False, True])
@pytest.mark.parametrize(
    "error", ["API Error: 429 rate_limit_error", "API Error: 529 overloaded", "API Error: 500"]
)
def test_temporary_errors_are_retried_in_both_modes(
    tmp_path: Path, subscription: bool, error: str
) -> None:
    ok = _done(json.dumps({"is_error": False, "result": "fine"}))
    runner = Runner(_error(error), ok)
    sleeps: list[float] = []
    result = _adapter(tmp_path, runner, sleeps, subscription=subscription).inspect("look")
    assert result.summary == "fine"
    assert runner.calls == 2 and len(sleeps) == 1


def test_the_retries_are_limited(tmp_path: Path) -> None:
    runner = Runner(_error("API Error: 500 internal"))
    with pytest.raises(AgentCallFailed, match="API Error: 500"):
        _adapter(tmp_path, runner, []).inspect("look")
    assert runner.calls == 4


class FailingReviewer(FakeReviewerAdapter):
    """Fails the calls for one unit, passes everything else."""

    def __init__(self, unit: str) -> None:
        super().__init__(verdicts=[PASS])
        self.unit = unit

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        if ticket == self.unit:
            raise AgentCallFailed("claude -p reported an error: Invalid API key")
        return super().review(ticket, diff_paths, criteria, objective_results, prompt)


def _agent(runs: int = 8) -> FakeCodingAgent:
    return FakeCodingAgent([ScriptedRun(agent_ok()) for _ in range(runs)])


def test_a_failed_implementer_call_uses_no_round_and_the_run_resumes(tmp_path: Path) -> None:
    folder, version = setup_project(tmp_path)
    stage = make_stage(folder, version)
    reviewer = FakeReviewerAdapter(verdicts=[PASS])
    stage.reviewer = reviewer
    failed = AgentResult(False, "Invalid API key", TokenUsage(0, 0), 0.0)
    agent = FakeCodingAgent([ScriptedRun(failed)])

    with pytest.raises(AgentCallFailed, match="Invalid API key"):
        stage.run(folder, agent, "")

    assert len(agent.calls) == 1
    assert reviewer.calls == []
    assert read_rounds(folder, "T-010") == []
    stage.run(folder, _agent(), "")
    assert len(read_rounds(folder, "T-010")) == 1


def test_a_failed_reviewer_call_uses_no_round(tmp_path: Path) -> None:
    folder, version = setup_project(tmp_path)
    stage = make_stage(folder, version)
    stage.reviewer = FailingReviewer("T-010")
    agent = _agent()

    with pytest.raises(AgentCallFailed, match="Invalid API key"):
        stage.run(folder, agent, "")

    assert len(agent.calls) == 1
    assert read_rounds(folder, "T-010") == []


def test_a_failed_final_check_is_not_done_and_runs_again(tmp_path: Path) -> None:
    folder, version = setup_project(tmp_path)
    stage = make_stage(folder, version)
    stage.reviewer = FailingReviewer(FINAL_ACCEPTANCE_MARKER)

    with pytest.raises(AgentCallFailed):
        stage.run(folder, _agent(), "")

    assert FINAL_ACCEPTANCE_MARKER not in {e.ticket for e in read_progress(folder)}
    reviewer = FakeReviewerAdapter(verdicts=[PASS])
    stage.reviewer = reviewer
    stage.run(folder, _agent(), "")
    assert reviewer.calls == [FINAL_ACCEPTANCE_MARKER]


def test_run_command_reports_a_failed_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_project(tmp_path)
    halted = OrchestratorResult(
        completed_stages=["tickets"],
        halted=True,
        halt_reason="call_failed",
        warnings=["claude -p reported an error: Invalid API key"],
    )

    def _build(folder: ProjectFolder, config: HarnessConfig, clock: Clock) -> StubOrchestrator:
        return StubOrchestrator(halted)

    monkeypatch.setattr(cli_module, "build_orchestrator", _build)

    result = CliRunner().invoke(app, ["run", "--project", str(tmp_path)])

    assert result.exit_code == 8
    assert "Invalid API key" in result.stdout


class InvalidKeyAgent:
    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        raise AgentCallFailed("claude -p reported an error: Invalid API key", cost_usd=0.02)


def test_a_failed_call_stops_the_orchestrator_and_is_in_the_run_log(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)
    orchestrator.coding_adapter = InvalidKeyAgent()

    result = orchestrator.run()

    assert result.halted and result.halt_reason == "call_failed"
    assert "Invalid API key" in result.warnings[0]
    logged = [e for e in read_run_log(folder) if e.prompt_template == "failed_call"]
    assert [e.estimated_cost_usd for e in logged] == [0.02]


@pytest.mark.parametrize("subscription", [False, True])
@pytest.mark.parametrize(
    ("status", "text"),
    [
        (429, "API Error: Request rejected (429) · Number of request tokens has exceeded"),
        (None, "API Error: Server is temporarily limiting requests (not your usage limit)"),
        (None, "API Error: Repeated 529 Overloaded errors"),
        (None, "API Error: Connection refused — check your network (ECONNREFUSED)"),
        (503, "API Error: Service unavailable"),
        (429, "API Error: slow down"),
    ],
)
def test_the_real_cli_messages_for_temporary_errors_are_retried(
    tmp_path: Path, subscription: bool, status: int | None, text: str
) -> None:
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": status,
        "result": text,
    }
    ok = _done(json.dumps({"is_error": False, "result": "fine"}))
    runner = Runner(_done(json.dumps(envelope), 1), ok)
    adapter = _adapter(tmp_path, runner, [], subscription=subscription)
    assert adapter.inspect("look").summary == "fine"
    assert runner.calls == 2


def test_the_reviewer_still_sees_the_changes_after_a_failed_review(tmp_path: Path) -> None:
    folder, version = setup_project(tmp_path)
    stage = make_stage(folder, version)
    stage.reviewer = FailingReviewer("T-010")
    first = FakeCodingAgent([ScriptedRun(agent_ok(), writes={"src/a.py": "x = 1\n"})])
    with pytest.raises(AgentCallFailed):
        stage.run(folder, first, "")

    reviewer = FakeReviewerAdapter(verdicts=[PASS])
    stage.reviewer = reviewer
    stage.run(folder, _agent(), "")  # the resumed implementer changes nothing

    assert reviewer.diff_paths_calls[0] == [folder.root / "src" / "a.py"]
    assert reviewer.diff_paths_calls[1] == []
    assert not list(folder.journal_dir.rglob("round-baseline.tmp"))


def test_failed_proposals_call_still_records_the_escalation(tmp_path: Path) -> None:
    class Broken:
        def inspect(self, prompt: str) -> AgentResult:
            raise AgentCallFailed("boom")

    folder, version = setup_project(tmp_path)
    stage = make_stage(folder, version, max_review_rounds=1)
    stage.proposals_inspector = Broken()
    stage.reviewer = FakeReviewerAdapter(
        verdicts=[review_result(passed=False, reasons=["no"], usage=TokenUsage(0, 0))]
    )

    with pytest.raises(EscalationRequired):
        stage.run(folder, _agent(), "")

    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.proposals[0].action == "accept_argument"
