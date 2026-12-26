"""Behavioural tests for the epic gate (T-670): acceptance tests written
first into a pending directory, activated when the epic closes, enforced
with the full suite and an epic-level review, escalating on exhaustion."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.claude_code import ReviewResult
from harness.adapters.text import TokenUsage
from harness.cli import app
from harness.contracts import Epic, TicketItem
from harness.core.clock import FrozenClock
from harness.core.errors import EscalationRequired
from harness.folder import ProjectFolder
from harness.freeze import freeze_spec
from harness.journal import (
    ProgressEntry,
    latest_escalation_for,
    read_acceptance_baseline,
    read_decisions,
    read_progress,
    read_rounds,
    record_progress,
)
from harness.sandbox import CommandResult, Sandbox
from harness.stages.implement import (
    ImplementStage,
    expand_units,
    parse_epic_file,
    plan_build_order,
)
from harness.stages.review import run_epic_gate_checks
from harness.stages.tickets import render_epic_md, render_ticket_md
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_reviewer import review_result
from tests.fakes.fake_tickets import epic_json, ticket_json
from tests.unit.test_cli import VALID_CONFIG

FIXED = datetime(2026, 1, 1, tzinfo=UTC)
PENDING_E01 = "spec/tickets/epics/E01/acceptance"
PENDING_E02 = "spec/tickets/epics/E02/acceptance"
TEST_E01 = f"{PENDING_E01}/test_e01_scenarios.py"
TEST_E02 = f"{PENDING_E02}/test_e02_scenarios.py"


class RecordingSandbox(Sandbox):
    """Records every command. Pytest runs on a path in `red_paths` exit 1
    (each path `red_budget` times), everything else is green; the baseline
    of a pending directory is red unless `green_baseline`."""

    def __init__(self, root: Path, *, red_e2e_runs: int = 0, green_baseline: bool = False) -> None:
        super().__init__(root=root)
        self.commands: list[list[str]] = []
        self.red_e2e_runs = red_e2e_runs
        self.green_baseline = green_baseline

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        self.commands.append(command)
        if command[0] == "pytest" and len(command) == 2:
            path = command[1]
            if path.startswith("spec/tickets/epics/") and not self.green_baseline:
                return CommandResult(exit_code=1, stdout="1 failed (expected)", stderr="")
            if path.startswith("tests/e2e/") and self.red_e2e_runs > 0:
                self.red_e2e_runs -= 1
                return CommandResult(exit_code=1, stdout="e2e failed", stderr="")
        return CommandResult(exit_code=0, stdout="ok", stderr="")


class UnitReviewer:
    """Passes every review; records ticket id, prompt, and how many sandbox
    commands had run by then."""

    def __init__(self, sandbox: RecordingSandbox) -> None:
        self.sandbox = sandbox
        self.calls: list[str] = []
        self.prompts: list[str] = []
        self.command_counts: list[int] = []

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        self.calls.append(ticket)
        self.prompts.append(prompt)
        self.command_counts.append(len(self.sandbox.commands))
        return review_result(passed=True, usage=TokenUsage(0, 0))


def write_project(tmp_path: Path) -> tuple[ProjectFolder, str]:
    """E01 (T-010 -> T-020) and E02 (depends on E01; T-030)."""
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_guidelines_md, "# Guidelines")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    version = freeze_spec(folder, FrozenClock(FIXED)).version
    e01 = Epic.model_validate(
        epic_json("E01", "core", scenarios=["Given a core When used Then ok"])
    )
    e02 = Epic.model_validate(
        epic_json("E02", "api", ["E01"], ["Given an api When called Then ok"])
    )
    folder.write_text(folder.spec_epic_md("E01", "core"), render_epic_md(e01, ["010", "020"]))
    folder.write_text(folder.spec_epic_md("E02", "api"), render_epic_md(e02, ["030"]))
    items = [
        ticket_json("010", "a", "E01", blocks=["020"]),
        ticket_json("020", "b", "E01"),
        ticket_json("030", "c", "E02", depends_on=["020"]),
    ]
    for raw in items:
        item = TicketItem.model_validate(raw)
        folder.write_text(
            folder.spec_tickets_dir / f"{item.id}-{item.slug}.md", render_ticket_md(item)
        )
    return folder, version


def run_of(summary: str, **writes: str) -> ScriptedRun:
    return ScriptedRun(agent_ok(summary), writes=dict(writes))


def two_epic_script() -> list[ScriptedRun | Exception]:
    return [
        run_of("e01 tests", **{TEST_E01: "def test_e01():\n    raise AssertionError\n"}),
        run_of("t010"),
        run_of("t020"),
        run_of("e02 tests", **{TEST_E02: "def test_e02():\n    raise AssertionError\n"}),
        run_of("t030"),
    ]


def make_stage(
    folder: ProjectFolder,
    version: str,
    sandbox: RecordingSandbox,
    reviewer: UnitReviewer,
    *,
    acceptance: bool = True,
    max_rounds: int = 3,
) -> ImplementStage:
    return ImplementStage(
        folder=folder,
        frozen_version=version,
        clock=FrozenClock(FIXED),
        sandbox=sandbox,
        reviewer=reviewer,
        max_review_rounds=max_rounds,
        epics_acceptance_tests=acceptance,
    )


def test_expand_units_orders_acceptance_tickets_then_close_per_epic() -> None:
    grouped = [("E01", ["T-010", "T-020"]), ("E02", ["T-030"])]
    assert expand_units(grouped, acceptance_tests=True) == [
        "E01::acceptance-test",
        "T-010",
        "T-020",
        "E01::close",
        "E02::acceptance-test",
        "T-030",
        "E02::close",
    ]
    assert expand_units(grouped, acceptance_tests=False) == [
        "T-010",
        "T-020",
        "E01::close",
        "T-030",
        "E02::close",
    ]


def test_epic_gate_checks_run_e2e_first_then_the_full_suite() -> None:
    sandbox = RecordingSandbox(Path("."))
    result = run_epic_gate_checks(sandbox, "tests/e2e/E01")
    pytest_runs = [c for c in sandbox.commands if c[0] == "pytest"]
    assert pytest_runs == [["pytest", "tests/e2e/E01"], ["pytest"]]
    assert result.all_passed
    sandbox.commands.clear()
    run_epic_gate_checks(sandbox, None)
    assert [c for c in sandbox.commands if c[0] == "pytest"] == [["pytest"]]


def test_a_red_e2e_run_fails_the_combined_gate_checks() -> None:
    sandbox = RecordingSandbox(Path("."), red_e2e_runs=1)
    assert not run_epic_gate_checks(sandbox, "tests/e2e/E01").tests_passed


def test_two_epic_run_follows_the_unit_order_and_activates_tests_at_the_gate(
    tmp_path: Path,
) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root)
    reviewer = UnitReviewer(sandbox)
    agent = FakeCodingAgent(two_epic_script())

    make_stage(folder, version, sandbox, reviewer).run(folder, agent, "")

    assert [e.ticket for e in read_progress(folder)] == [
        "E01::acceptance-test",
        "T-010",
        "T-020",
        "E01::close",
        "E02::acceptance-test",
        "T-030",
        "E02::close",
        "__final_acceptance__",
    ]
    assert reviewer.calls == [
        "E01::acceptance-test",
        "T-010",
        "T-020",
        "E01::close",
        "E02::acceptance-test",
        "T-030",
        "E02::close",
        "__final_acceptance__",
    ]
    # the acceptance-test IA is told the pending dir and the scenarios
    first_prompt = agent.calls[0][1]
    assert PENDING_E01 in first_prompt.replace("\\", "/")  # a Windows path there
    assert "Given a core When used Then ok" in first_prompt
    # ticket prompts point at the pending tests but never ask to touch them
    ticket_prompt = agent.calls[1][1]
    assert (
        PENDING_E01 in ticket_prompt.replace("\\", "/") and "do not modify" in ticket_prompt.lower()
    )
    # baseline recorded red
    baseline = read_acceptance_baseline(folder, "E01")
    assert baseline is not None and baseline.expected_red
    # activation: moved out of the pending dir into tests/e2e/<epic>/
    assert (folder.root / "tests" / "e2e" / "E01" / "test_e01_scenarios.py").is_file()
    assert not (folder.root / TEST_E01).exists()
    assert (folder.root / "tests" / "e2e" / "E02" / "test_e02_scenarios.py").is_file()


def test_pending_tests_are_only_ever_run_as_the_baseline_and_never_by_ticket_gates(
    tmp_path: Path,
) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root)
    make_stage(folder, version, sandbox, UnitReviewer(sandbox)).run(
        folder, FakeCodingAgent(two_epic_script()), ""
    )

    commands = sandbox.commands
    touching_pending = [c for c in commands if any("spec/tickets/epics/" in a for a in c)]
    assert touching_pending == [
        ["ruff", "check", PENDING_E01],
        ["pytest", PENDING_E01],
        ["ruff", "check", PENDING_E02],
        ["pytest", PENDING_E02],
    ]
    # the close gate: e2e first, then the full suite, after activation
    e2e_index = commands.index(["pytest", "tests/e2e/E01"])
    assert ["pytest"] in commands[e2e_index + 1 :]
    assert commands.index(["pytest", PENDING_E01]) < e2e_index


def test_the_final_pass_runs_the_regression_net_once_before_the_reviewer(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root)
    reviewer = UnitReviewer(sandbox)
    make_stage(folder, version, sandbox, reviewer).run(
        folder, FakeCodingAgent(two_epic_script()), ""
    )

    start = reviewer.command_counts[reviewer.calls.index("E02::close")]
    final = reviewer.command_counts[reviewer.calls.index("__final_acceptance__")]
    between = sandbox.commands[start:final]
    assert [c for c in between if c == ["pytest"]] == [["pytest"]]  # exactly one full pytest


def test_a_green_baseline_is_a_major_finding_in_the_reviewer_prompt(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root, green_baseline=True)
    reviewer = UnitReviewer(sandbox)
    agent = FakeCodingAgent([run_of("tests", **{TEST_E01: "def test_x():\n    pass\n"})])

    with pytest.raises(EscalationRequired):
        make_stage(folder, version, sandbox, reviewer, max_rounds=1).run(folder, agent, "")

    assert "F-OBJ-B1" in reviewer.prompts[0]
    assert "does not test the epic" in reviewer.prompts[0]
    baseline = read_acceptance_baseline(folder, "E01")
    assert baseline is not None and not baseline.expected_red
    first = read_rounds(folder, "E01::acceptance-test")[0]
    assert first.findings.verdict == "changes_requested"  # the reviewer said pass; the gate refused
    assert any(f.id == "F-OBJ-B1" and f.severity == "major" for f in first.findings.findings)


def test_missing_acceptance_test_files_are_a_blocking_objective_finding(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root)
    reviewer = UnitReviewer(sandbox)
    agent = FakeCodingAgent([run_of("forgot to write anything")])

    with pytest.raises(EscalationRequired):
        make_stage(folder, version, sandbox, reviewer, max_rounds=1).run(folder, agent, "")

    assert reviewer.calls == []  # objective red: no reviewer turn
    findings = read_rounds(folder, "E01::acceptance-test")[0].findings.findings
    assert "no acceptance test files" in findings[0].description


def test_a_red_epic_gate_runs_the_close_dialogue_until_green(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root, red_e2e_runs=1)
    reviewer = UnitReviewer(sandbox)
    script = two_epic_script()
    script.insert(3, run_of("fixed the e2e failure"))  # the E01::close round
    agent = FakeCodingAgent(script)

    make_stage(folder, version, sandbox, reviewer).run(folder, agent, "")

    close_prompt = agent.calls[3][1]
    assert "epic gate of epic E01 did not pass" in close_prompt
    assert "e2e failed" in close_prompt  # the failing output
    assert "weakening, deleting or skipping" in close_prompt
    rounds = read_rounds(folder, "E01::close")
    assert [r.findings.verdict for r in rounds] == ["pass"]
    closed = {e.ticket: e for e in read_progress(folder)}["E01::close"]
    assert closed.rounds == 1


def test_epic_gate_exhaustion_escalates_with_proposals_and_resume_restarts_at_the_gate(
    tmp_path: Path,
) -> None:
    folder, version = write_project(tmp_path)
    folder.write_text(folder.harness_config_yaml, VALID_CONFIG)
    sandbox = RecordingSandbox(folder.root, red_e2e_runs=99)
    reviewer = UnitReviewer(sandbox)
    script = two_epic_script()[:3] + [run_of("tried to fix")]
    agent = FakeCodingAgent(script)
    stage = make_stage(folder, version, sandbox, reviewer, max_rounds=1)

    with pytest.raises(EscalationRequired):
        stage.run(folder, agent, "")

    escalation = latest_escalation_for(folder, "E01::close")
    assert escalation is not None and escalation.kind == "epic_gate"
    assert escalation.proposals and escalation.resolution is None
    done = {e.ticket for e in read_progress(folder)}
    assert {"E01::acceptance-test", "T-010", "T-020"} <= done and "E01::close" not in done

    outcome = CliRunner().invoke(
        app, ["resolve", "--project", str(tmp_path), "--ticket", "E01::close", "--choose", "1"]
    )
    assert outcome.exit_code == 0, outcome.output

    sandbox.red_e2e_runs = 0  # the human fixed it
    resumed_agent = FakeCodingAgent(
        [
            run_of("e02 tests", **{TEST_E02: "def test_e02():\n    raise AssertionError\n"}),
            run_of("t030"),
        ]
    )
    stage.run(folder, resumed_agent, "")

    assert len(resumed_agent.calls) == 2  # E02's units only: E01's tickets were not redone
    assert "E01::close" in {e.ticket for e in read_progress(folder)}


def test_status_shows_each_epics_acceptance_state_and_proposals(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    folder.write_text(folder.harness_config_yaml, VALID_CONFIG)
    sandbox = RecordingSandbox(folder.root, red_e2e_runs=99)
    stage = make_stage(folder, version, sandbox, UnitReviewer(sandbox), max_rounds=1)
    with pytest.raises(EscalationRequired):
        stage.run(folder, FakeCodingAgent(two_epic_script()[:3] + [run_of("x")]), "")

    out = CliRunner().invoke(app, ["status", "--project", str(tmp_path)]).output

    assert "E01: 2 done / 0 pending | acceptance tests: activated | gate: escalated" in out
    assert "E02: 0 done / 1 pending | acceptance tests: pending | gate: pending" in out
    assert "[epic_gate] E01::close" in out


def test_acceptance_tests_off_means_no_units_one_decision_and_a_full_suite_gate(
    tmp_path: Path,
) -> None:
    folder, version = write_project(tmp_path)
    sandbox = RecordingSandbox(folder.root)
    reviewer = UnitReviewer(sandbox)
    agent = FakeCodingAgent([run_of("t010"), run_of("t020"), run_of("t030")])

    make_stage(folder, version, sandbox, reviewer, acceptance=False).run(folder, agent, "")

    units = [e.ticket for e in read_progress(folder)]
    assert not any("acceptance-test" in u for u in units)
    assert units == ["T-010", "T-020", "E01::close", "T-030", "E02::close", "__final_acceptance__"]
    assert not any(a.startswith("tests/e2e") for c in sandbox.commands for a in c)
    assert [d.conflict for d in read_decisions(folder)] == [
        "implementation.epics.acceptance_tests is false"
    ]
    assert "disabled" in agent.calls[0][1]


def test_resume_skips_recorded_units_and_reruns_an_unrecorded_gate(tmp_path: Path) -> None:
    folder, version = write_project(tmp_path)
    for unit in ("E01::acceptance-test", "T-010", "T-020"):
        record_progress(
            folder,
            ProgressEntry(timestamp=FIXED, ticket=unit, summary="done", frozen_version=version),
        )
    # the pending test file exists from the earlier run
    folder.write_text(folder.root / TEST_E01, "def test_e01():\n    raise AssertionError\n")
    sandbox = RecordingSandbox(folder.root)
    reviewer = UnitReviewer(sandbox)
    agent = FakeCodingAgent(
        [
            run_of("e02 tests", **{TEST_E02: "def test_e02():\n    raise AssertionError\n"}),
            run_of("t030"),
        ]
    )

    make_stage(folder, version, sandbox, reviewer).run(folder, agent, "")

    assert len(agent.calls) == 2  # nothing of E01's recorded units was redone
    assert reviewer.calls[0] == "E01::close"  # the unrecorded gate unit is re-run first
    assert (folder.root / "tests" / "e2e" / "E01" / "test_e01_scenarios.py").is_file()


def test_epic_review_template_calls_a_weakened_acceptance_test_a_blocker() -> None:
    from harness.prompts import DEFAULT_TEMPLATE_DIR

    text = (DEFAULT_TEMPLATE_DIR / "v1" / "epic_review.md").read_text(encoding="utf-8")
    assert "weakened, skipped or deleted acceptance test" in text and "`blocker`" in text


def test_epic_file_round_trip_keeps_goal_and_scenarios_for_the_final_prompt() -> None:
    epic = Epic.model_validate(epic_json("E01", "core", scenarios=["S1", "S2"]))
    spec = parse_epic_file(Path("E01-core.md"), render_epic_md(epic, ["010"]))
    assert spec.goal == "Deliver core."
    assert spec.scenarios == ["S1", "S2"]
    assert plan_build_order([], [spec]) == [("E01", [])]
    assert spec.ticket_ids == ["T-010"]
