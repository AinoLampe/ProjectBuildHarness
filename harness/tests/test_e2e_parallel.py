"""End-to-end pipeline in parallel mode (PBH-10): the whole orchestrator with
fakes, real git worktrees, a forced merge conflict, and equivalence with the
sequential run."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.text import GenerationResult
from harness.budget import BudgetGuard
from harness.cli import app
from harness.config import load_config
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.gates import GateResponse
from harness.journal import read_merges, read_progress, read_run_log
from harness.orchestrator import Orchestrator
from tests.fakes.fake_interview import auto_answers
from tests.fakes.fake_parallel import ParallelAgent, RootSandbox
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import epic_json, plan_result, ticket_json, tickets_result
from tests.test_e2e_pipeline import CONFIG_YAML, FIXED, AlwaysPassReviewer, text_script

runner = CliRunner()

PARALLEL_CONFIG = (
    CONFIG_YAML + "  parallel_implementation_enabled: true\n  max_parallel_sessions: 2\n"
)
UNITS = {"T-010", "T-020", "E01::close", "__final_acceptance__"}


def two_ticket_script() -> list[GenerationResult | Exception]:
    return [
        *text_script()[:-2],
        plan_result(epic_json()),
        tickets_result(ticket_json("010", "alpha"), ticket_json("020", "beta")),
    ]


def build(
    tmp_path: Path, config_text: str, agent: ParallelAgent
) -> tuple[Orchestrator, ProjectFolder]:
    project = tmp_path / "project"
    folder = ProjectFolder(project)
    folder.write_text(folder.requirements_md, "build an authenticated project API")
    (project / "harness.config.yaml").write_text(config_text, encoding="utf-8")
    config = load_config(project / "harness.config.yaml")
    text = FakeTextAdapter(script=two_ticket_script())
    orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text,
        guidelines_adapter=text,
        tickets_adapter=text,
        coding_adapter=agent,
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=RootSandbox(project),
        gate_io=lambda artifact: GateResponse(decision="approve"),
        ask_user=auto_answers,
        budget_guard=BudgetGuard(max_usd_per_run=1000, warn_at_usd=900),
    )
    return orchestrator, folder


def clean_files() -> dict[tuple[str, str], list[dict[str, str]]]:
    return {
        ("implement", "T-010"): [{"src/alpha.py": "ALPHA = 1\n"}],
        ("implement", "T-020"): [{"src/beta.py": "BETA = 2\n"}],
    }


@pytest.mark.parametrize("parallel", [False, True], ids=["sequential", "parallel"])
def test_pipeline_completes_the_same_units_in_both_modes(tmp_path: Path, parallel: bool) -> None:
    agent = ParallelAgent(clean_files())
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG if parallel else CONFIG_YAML, agent)

    result = orchestrator.run()

    assert result.halted is False
    assert {e.ticket for e in read_progress(folder)} == UNITS
    assert (folder.root / "src" / "alpha.py").exists()
    assert (folder.root / "src" / "beta.py").exists()
    sessions = {e.session for e in read_run_log(folder) if e.stage == "implement"}
    if parallel:
        assert {s for s in sessions if s} == {"T-010", "T-020"}
        assert {m.status for m in read_merges(folder)} == {"clean"}
    else:
        assert sessions <= {None}
        assert read_merges(folder) == []


def test_forced_merge_conflict_is_resolved_and_visible_in_status_and_log(tmp_path: Path) -> None:
    files = {
        ("implement", "T-010"): [{"src/shared.py": "VALUE = 'alpha'\n"}],
        ("implement", "T-020"): [{"src/shared.py": "VALUE = 'beta'\n"}],
        ("resolve", "T-020"): [{"src/shared.py": "VALUE = 'alpha+beta'\n"}],
    }
    agent = ParallelAgent(files)
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, agent)
    # T-010 is merged first, so that T-020 is the one that conflicts
    shared = folder.root / "src" / "shared.py"
    agent.after = {"T-020": lambda: shared.exists()}

    result = orchestrator.run()

    assert result.halted is False
    assert {e.ticket for e in read_progress(folder)} == UNITS
    assert (folder.root / "src" / "shared.py").read_text(encoding="utf-8") == (
        "VALUE = 'alpha+beta'\n"
    )
    assert {m.unit: m.status for m in read_merges(folder)} == {
        "T-010": "clean",
        "T-020": "resolved",
    }

    status = runner.invoke(app, ["status", "--project", str(folder.root)])
    assert status.exit_code == 0
    assert "Parallel implementation: on (up to 2 sessions)" in status.stdout
    assert "E01: [T-010, T-020]" in status.stdout
    assert "T-020: resolved [src/shared.py]" in status.stdout
    assert "T-010: merged" in status.stdout

    log = runner.invoke(app, ["log", "--project", str(folder.root), "--session", "T-020"])
    assert "session=T-020" in log.stdout
    assert "session=T-010" not in log.stdout
