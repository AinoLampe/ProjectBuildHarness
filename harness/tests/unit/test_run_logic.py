"""The run logic the terminal and the UI share (PBH-30)."""

from pathlib import Path

import pytest

from harness import setup_run
from harness.cli import app
from harness.core.errors import (
    AdapterError,
    BudgetExceeded,
    ConfigError,
    GateRejected,
    PreflightFailed,
    StageError,
)
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest, GateResponse
from harness.journal import latest_gate_outcome, read_run_log
from harness.orchestrator import Orchestrator, OrchestratorResult
from harness.outcome import EXIT_CODES, Kind, execute, outcome_of
from harness.state import read_state
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.pipeline import build_orchestrator
from tests.fakes.scripts import text_script


def result(reason: str | None, warnings: list[str] | None = None, **kw: str) -> OrchestratorResult:
    return OrchestratorResult(
        completed_stages=["requirements"],
        halted=reason is not None,
        halt_reason=reason,
        warnings=warnings or [],
        **kw,
    )


@pytest.mark.parametrize(
    ("ending", "kind", "exit_code"),
    [
        (result(None), "finished", 0),
        (result(None, ["drift"]), "finished_with_warnings", 4),
        (result("escalation"), "escalation", 5),
        (result("phase_boundary"), "phase_boundary", 2),
        (result("usage_limit"), "usage_limit", 6),
        (result("call_failed"), "call_failed", 8),
        (result("setup_error", problem="SandboxSetupError"), "container_unavailable", 7),
        (result("setup_error", problem="ProjectNotReady"), "project_not_ready", 7),
        (result("not_ready"), "files_changed", 7),
        (result("something new"), "harness_error", 1),
    ],
)
def test_every_result_of_a_run_has_a_kind(
    ending: OrchestratorResult, kind: Kind, exit_code: int
) -> None:
    outcome = outcome_of(ending)
    assert (outcome.kind, outcome.exit_code) == (kind, exit_code)
    assert outcome.completed_stages == ["requirements"]


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (BudgetExceeded("over"), "budget_reached"),
        (GateRejected("no"), "rejected_twice"),
        (PreflightFailed("no claude"), "preflight_failed"),
        (ConfigError("bad"), "invalid_config"),
        (AdapterError("500"), "call_failed"),
        (StageError("no file"), "harness_error"),
        (RuntimeError("boom"), "unexpected_error"),
    ],
)
def test_every_failure_of_a_run_has_a_kind(error: Exception, kind: Kind) -> None:
    def run() -> OrchestratorResult:
        raise error

    outcome = execute(run)
    assert outcome.kind == kind
    assert str(error) in outcome.messages[0]
    assert outcome.exit_code == EXIT_CODES[kind]


def test_an_error_the_caller_handles_itself_passes_through() -> None:
    def run() -> OrchestratorResult:
        raise KeyError("x")

    with pytest.raises(KeyError):
        execute(run, passthrough=(KeyError,))


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (BudgetExceeded("$5.00 spent"), "the budget of this run is reached"),
        (GateRejected("still wrong"), "rejected a second time"),
        (RuntimeError("boom"), "an unexpected error"),
    ],
)
def test_run_reports_a_failure_instead_of_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, words: str
) -> None:
    from typer.testing import CliRunner

    import harness.cli as cli

    orchestrator, _folder, _text, _coding = build_orchestrator(tmp_path)

    def fail() -> OrchestratorResult:
        raise error

    monkeypatch.setattr(orchestrator, "run", fail)

    def build(*_args: object) -> Orchestrator:
        return orchestrator

    def passes(*_args: object) -> None:
        return None

    monkeypatch.setattr(cli, "build_orchestrator", build)
    monkeypatch.setattr(setup_run, "preflight_sandbox", passes)

    ran = CliRunner().invoke(app, ["run", "--project", str(tmp_path)])

    assert ran.exit_code == 1, ran.output
    assert words in ran.output
    assert str(error) in ran.output
    # only what nobody foresaw comes with its traceback, to be reported
    assert ("Traceback" in ran.output) is isinstance(error, RuntimeError)


def test_stages_report_their_start_and_end(tmp_path: Path) -> None:
    orchestrator, _folder, _text, _coding = build_orchestrator(tmp_path)
    seen: list[tuple[str, str]] = []
    orchestrator.on_stage = lambda stage, event: seen.append((stage, event))

    assert not orchestrator.run().halted

    stages = ["requirements", "survey", "concept", "guidelines", "freeze", "tickets", "implement"]
    assert seen == [(stage, event) for stage in stages for event in ("start", "end")]


def test_an_approval_request_says_what_is_decided_about(tmp_path: Path) -> None:
    asked: list[ApprovalRequest] = []

    def reject_once(request: ApprovalRequest) -> GateResponse:
        asked.append(request)
        if request.stage == "concept" and not request.second_attempt:
            return GateResponse("reject", feedback="be shorter")
        return GateResponse("approve")

    config = CONFIG_YAML.replace("concept: auto_approve", "concept: interactive")
    orchestrator, folder, text, _coding = build_orchestrator(
        tmp_path, gate_io=reject_once, config_text=config
    )
    # the four calls of the concept stage, twice
    text.queue(*text_script()[:4], front=True)

    assert not orchestrator.run().halted

    first, second = [r for r in asked if r.stage == "concept"]
    assert first.path == folder.spec_concept_md
    assert not first.second_attempt
    assert second.second_attempt
    assert second.feedback == "be shorter"
    assert second.rejected_text == first.text
    outcome = latest_gate_outcome(folder, "concept")
    assert outcome is not None and outcome.decision == "approve"


def test_the_state_can_be_read_while_a_run_writes_the_log(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)
    orchestrator.run()
    entries = len(read_run_log(folder))
    with folder.journal_run_log.open("a", encoding="utf-8") as log:
        log.write('{"timestamp": "2026-')

    assert len(read_run_log(folder)) == entries
    state = read_state(ProjectFolder(tmp_path), orchestrator.config)
    assert state.approvals["concept"] == "approve"
    assert state.approvals["survey"] == "not needed (greenfield)"
    assert state.implementation.startswith("finished")
    assert [epic.gate for epic in state.epics] == ["passed"] * len(state.epics)


def test_a_state_with_broken_files_is_still_readable(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)
    orchestrator.run()
    next(folder.spec_tickets_epics_dir.glob("E*.md")).write_bytes(b"\xff\xfe")
    folder.spec_checks_yaml.write_text("checks: [", encoding="utf-8")

    state = read_state(folder, orchestrator.config)

    assert state.epics == []
    assert state.checks == "(spec/checks.yaml is invalid)"
