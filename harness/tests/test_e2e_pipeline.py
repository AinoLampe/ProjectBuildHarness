"""End-to-end pipeline test (T-240): the whole orchestrator across
`concept -> guidelines -> freeze -> tickets -> implement`, with no real
models, containers, or spend — the workhorse test that proves the v0
skeleton actually walks (guidelines §4.3).
"""

import json
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness.adapters.claude_code import ReviewResult
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.adapters.text import GenerationResult, TokenUsage
from harness.budget import BudgetGuard
from harness.config import load_config
from harness.core.clock import FrozenClock
from harness.core.errors import BudgetExceeded, GateRejected
from harness.folder import ProjectFolder
from harness.freeze import latest_version
from harness.gates import ApprovalRequest, GateIO, GateResponse
from harness.journal import read_decisions, read_progress, read_run_log
from harness.orchestrator import Orchestrator
from harness.sandbox import CommandResult, Sandbox
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_guidelines import with_checks
from tests.fakes.fake_interview import ALL_READY_JSON, NO_BLOCKING_JSON, auto_answers
from tests.fakes.fake_reviewer import review_result
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import (
    epic_json,
    plan_result,
    single_epic_script,
    ticket_json,
    tickets_result,
)

FIXED = datetime(2026, 1, 1, tzinfo=UTC)

NO_BLOCKING = NO_BLOCKING_JSON

READY_CONCEPT = """# Concept

## Components
Auth service, API gateway.

## Data Model
User, Project.

## External Interfaces
REST API.

## Technology Stack
Python, Postgres.

## Data and Control Flows
Request flows through the gateway.

## Phasing
No phasing is needed for this project.
"""

PHASED_CONCEPT = READY_CONCEPT.replace(
    "No phasing is needed for this project.",
    "```yaml\nphases:\n  - id: phase-1\n    name: MVP\n    scope: core\n    active: true\n"
    "  - id: phase-2\n    name: Later\n    scope: rest\n    active: false\n"
    "stop_after_active_phase: true\n```",
)

GUIDELINES_TEXT = with_checks("# Guidelines\n\nTest-first, typed, small modules.")
CONSOLIDATION_NO_CONFLICT = (
    '{"conflict_found": false, "conflict": null, "resolution": null, "revised_concept": null}'
)

CONFIG_YAML = """
project:
  name: e2e-project
  root: .
  requirements: requirements.md

models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }

gates:
  requirements: auto_approve
  concept: auto_approve
  guidelines: auto_approve
  tickets: auto_approve
  phase_boundary: stop

budget:
  max_usd_per_run: 1000
  warn_at_usd: 900

requirements:
  mode: passthrough

implementation:
  epics:
    acceptance_tests: false
"""


# The same project, run on a Claude subscription (PBH-3): aliases instead of
# rate-table models, no API provider, and no USD budget enforcement.
SUBSCRIPTION_CONFIG_YAML = (
    CONFIG_YAML.replace("models:\n", "runtime:\n  backend: claude_subscription\n\nmodels:\n", 1)
    .replace("{ provider: anthropic, model: claude-opus-4-8 }", "{ model: opus }")
    .replace("{ provider: anthropic, model: claude-sonnet-4-6 }", "{ model: sonnet }")
    .replace(
        "{ agent: claude-code,  model: claude-sonnet-4-6 }", "{ agent: claude-code, model: sonnet }"
    )
    .replace(
        "{ agent: claude-code,  model: claude-opus-4-8 }", "{ agent: claude-code, model: opus }"
    )
)


class FakeSandbox(Sandbox):
    """Confinement behaves for real (pure path logic); command execution
    never touches Docker — automated checks always report green."""

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        return CommandResult(exit_code=0, stdout=f"{command[0]} ok", stderr="")


class AlwaysPassReviewer:
    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        return review_result(passed=True, reasons=[], usage=TokenUsage(0, 0))


def text_script(concept_text: str = READY_CONCEPT) -> list[GenerationResult | Exception]:
    return [
        GenerationResult(text=NO_BLOCKING, usage=TokenUsage(10, 10)),  # brainstorm
        GenerationResult(text=concept_text, usage=TokenUsage(10, 10)),  # concept write
        GenerationResult(text=NO_BLOCKING, usage=TokenUsage(10, 10)),  # self-review
        GenerationResult(text=ALL_READY_JSON, usage=TokenUsage(10, 10)),  # readiness
        GenerationResult(text=GUIDELINES_TEXT, usage=TokenUsage(10, 10)),  # guidelines
        GenerationResult(text=CONSOLIDATION_NO_CONFLICT, usage=TokenUsage(10, 10)),
        *single_epic_script(),  # epic plan + one epic's tickets
    ]


def coding_script() -> list[ScriptedRun | Exception]:
    return [
        ScriptedRun(result=agent_ok("implemented")),
        ScriptedRun(result=agent_ok("matches requirements")),
    ]


def build_orchestrator(
    tmp_path: Path,
    *,
    config_text: str = CONFIG_YAML,
    concept_text: str = READY_CONCEPT,
    max_usd_per_run: float | None = None,
    gate_io: GateIO | None = None,
    text_script_override: list[GenerationResult | Exception] | None = None,
) -> tuple[Orchestrator, ProjectFolder, FakeTextAdapter, FakeCodingAgent]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build an authenticated project API")
    config_path = tmp_path / "harness.config.yaml"
    config_path.write_text(config_text, encoding="utf-8")
    config = load_config(config_path)

    text_adapter = FakeTextAdapter(script=text_script_override or text_script(concept_text))
    coding_agent = FakeCodingAgent(script=coding_script())
    budget = BudgetGuard(
        max_usd_per_run=max_usd_per_run or config.budget.max_usd_per_run,
        warn_at_usd=config.budget.warn_at_usd,
        enforce=not config.subscription_mode,
    )

    def default_io(_request: ApprovalRequest) -> GateResponse:
        return GateResponse(decision="approve")

    io = gate_io if gate_io is not None else default_io

    orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text_adapter,
        guidelines_adapter=text_adapter,
        tickets_adapter=text_adapter,
        coding_adapter=coding_agent,
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=FakeSandbox(root=tmp_path),
        gate_io=io,
        ask_user=auto_answers,
        budget_guard=budget,
    )
    return orchestrator, folder, text_adapter, coding_agent


def test_full_pipeline_runs_green_end_to_end_with_no_phasing(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)

    result = orchestrator.run()

    assert result.halted is False
    assert folder.spec_concept_md.exists()
    assert folder.spec_open_questions_md.exists()
    assert folder.spec_phasing_yaml.exists()
    assert folder.spec_guidelines_md.exists()
    assert (folder.spec_tickets_dir / "000-overview.md").exists()
    assert (tmp_path / "tickets.zip").exists()
    assert latest_version(folder) is not None

    progress = read_progress(folder)
    assert {e.ticket for e in progress} == {"T-010", "E01::close", "__final_acceptance__"}
    # no concept/guidelines conflict in this run — only the configured-off record (T-670)
    assert [d.conflict for d in read_decisions(folder)] == [
        "implementation.epics.acceptance_tests is false"
    ]


def test_crash_and_resume_continues_from_first_incomplete_unit(tmp_path: Path) -> None:
    # First run completes the spec stages; simulate a crash before implementation
    # by handing the orchestrator a coding agent with an empty script up front.
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    config_path = tmp_path / "harness.config.yaml"
    config_path.write_text(CONFIG_YAML, encoding="utf-8")
    config = load_config(config_path)

    text_adapter = FakeTextAdapter(script=text_script())
    crashing_orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text_adapter,
        guidelines_adapter=text_adapter,
        tickets_adapter=text_adapter,
        coding_adapter=FakeCodingAgent(script=[]),  # crashes on first implement call
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=FakeSandbox(root=tmp_path),
        gate_io=lambda artifact: GateResponse(decision="approve"),
        ask_user=auto_answers,
        budget_guard=BudgetGuard(max_usd_per_run=1000, warn_at_usd=900),
    )
    # the fake's exhausted-script AdapterError halts the run cleanly (PBH-42)
    assert crashing_orchestrator.run().halt_reason == "call_failed"

    # spec stages already completed and frozen before the crash
    assert folder.spec_concept_md.exists()
    assert folder.spec_guidelines_md.exists()
    assert (folder.spec_tickets_dir / "000-overview.md").exists()
    version_before_resume = latest_version(folder)

    # resume: a fresh orchestrator with a coding agent that can finish the job
    resumed_coding_agent = FakeCodingAgent(script=coding_script())
    resumed_orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text_adapter,
        guidelines_adapter=text_adapter,
        tickets_adapter=text_adapter,
        coding_adapter=resumed_coding_agent,
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=FakeSandbox(root=tmp_path),
        gate_io=lambda artifact: GateResponse(decision="approve"),
        ask_user=auto_answers,
        budget_guard=BudgetGuard(max_usd_per_run=1000, warn_at_usd=900),
    )

    result = resumed_orchestrator.run()

    assert result.halted is False
    assert latest_version(folder) == version_before_resume  # not re-frozen
    assert {e.ticket for e in read_progress(folder)} == {
        "T-010",
        "E01::close",
        "__final_acceptance__",
    }


def test_budget_exceeded_halts_the_pipeline_mid_run(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path, max_usd_per_run=0.000001)

    with pytest.raises(BudgetExceeded):
        orchestrator.run()

    assert not folder.spec_guidelines_md.exists()


def test_gate_rejection_halts_the_pipeline(tmp_path: Path) -> None:
    # a rejection triggers one regeneration attempt (T-320); since gate_io
    # rejects unconditionally, the *second* rejection is the one that halts —
    # so the concept-stage's three calls (brainstorm/write/self-review) are
    # scripted twice.
    interactive_config = CONFIG_YAML.replace("concept: auto_approve", "concept: interactive")
    concept_round = text_script()[:4]
    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path,
        config_text=interactive_config,
        gate_io=lambda artifact: GateResponse(decision="reject", feedback="needs work"),
        text_script_override=concept_round + concept_round,
    )

    with pytest.raises(GateRejected):
        orchestrator.run()

    assert not folder.spec_guidelines_md.exists()


def test_gate_approve_path_proceeds(tmp_path: Path) -> None:
    interactive_config = CONFIG_YAML.replace("concept: auto_approve", "concept: interactive")
    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path,
        config_text=interactive_config,
        gate_io=lambda artifact: GateResponse(decision="approve"),
    )

    result = orchestrator.run()

    assert result.halted is False
    assert folder.spec_guidelines_md.exists()


def test_auto_approve_gate_path_never_prompts(tmp_path: Path) -> None:
    prompted: list[str] = []

    def spy_io(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        prompted.append(artifact)
        return GateResponse(decision="approve")

    orchestrator, _folder, _text, _coding = build_orchestrator(tmp_path, gate_io=spy_io)
    orchestrator.run()

    assert prompted == []  # gates.concept/guidelines/tickets are all auto_approve


def test_phase_stop_halts_after_implementing_the_active_phase(tmp_path: Path) -> None:
    # concept §6.3/§11: implement the active phase, *then* stop at the
    # boundary — implementation must not be skipped entirely.
    later = [
        plan_result(epic_json()),
        tickets_result(
            ticket_json("010", "thing", phase="phase-1"),
            ticket_json("020", "later", phase="phase-2"),
        ),
    ]
    orchestrator, _folder, _text, coding_agent = build_orchestrator(
        tmp_path,
        text_script_override=[*text_script(PHASED_CONCEPT)[:-2], *later],
        concept_text=PHASED_CONCEPT,
        config_text=CONFIG_YAML + "  phasing: concept_decides\n",
    )

    result = orchestrator.run()

    assert result.halted is True
    assert result.halt_reason == "phase_boundary"
    assert "implement" in result.completed_stages
    assert len(coding_agent.calls) > 0


# -- subscription mode: no API key anywhere (PBH-16) ---------------------------


def _envelope(text: str, usage: TokenUsage) -> "subprocess.CompletedProcess[str]":
    body = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "stop_reason": "end_turn",
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens},
    }
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(body), stderr="")


class _ClaudeCliReplay:
    """A fake `claude -p` process runner replaying the scripted text results as
    CLI envelopes, and recording the environment of every call."""

    def __init__(self, script: list[GenerationResult | Exception]) -> None:
        self._results = [r for r in script if isinstance(r, GenerationResult)]
        self.envs: list[dict[str, str]] = []
        self.stdins: list[str] = []

    def __call__(
        self, command: list[str], cwd: Path, stdin: str, env: Mapping[str, str]
    ) -> "subprocess.CompletedProcess[str]":
        self.envs.append(dict(env))
        self.stdins.append(stdin)
        result = self._results.pop(0)
        return _envelope(result.text, result.usage)


def test_full_pipeline_runs_in_subscription_mode_without_an_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-never-reach-claude")
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build an authenticated project API")
    (tmp_path / "harness.config.yaml").write_text(SUBSCRIPTION_CONFIG_YAML, encoding="utf-8")
    config = load_config(tmp_path / "harness.config.yaml")
    assert config.subscription_mode

    replay = _ClaudeCliReplay(text_script())
    text_adapter = ClaudeCodeTextAdapter("opus", process_runner=replay)
    orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text_adapter,
        guidelines_adapter=text_adapter,
        tickets_adapter=text_adapter,
        coding_adapter=FakeCodingAgent(script=coding_script()),
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=FakeSandbox(root=tmp_path),
        gate_io=lambda artifact: GateResponse(decision="approve"),
        ask_user=auto_answers,
        budget_guard=BudgetGuard(max_usd_per_run=0.000001, warn_at_usd=0.0, enforce=False),
    )

    result = orchestrator.run()

    assert result.halted is False
    assert result.completed_stages == [
        "requirements",
        "survey",
        "concept",
        "guidelines",
        "freeze",
        "tickets",
        "implement",
    ]
    assert folder.spec_concept_md.exists() and folder.spec_guidelines_md.exists()
    assert (folder.spec_tickets_dir / "000-overview.md").exists()
    assert {e.ticket for e in read_progress(folder)} == {
        "T-010",
        "E01::close",
        "__final_acceptance__",
    }
    # every text call went through the (fake) CLI, never with an API credential
    assert len(replay.envs) == len(text_script())
    assert all("ANTHROPIC_API_KEY" not in env for env in replay.envs)
    assert any("build an authenticated project API" in stdin for stdin in replay.stdins)
    assert not [e for e in read_run_log(folder) if e.provider_or_agent == "anthropic"]
