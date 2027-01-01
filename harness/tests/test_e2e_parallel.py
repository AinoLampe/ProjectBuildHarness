"""End-to-end pipeline in parallel mode (PBH-10): the whole orchestrator with
fakes, real git worktrees, a forced merge conflict, and equivalence with the
sequential run."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.cli import app
from harness.journal import read_merges, read_progress, read_run_log
from tests.fakes.configs import CONFIG_YAML, PARALLEL_CONFIG
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.pipeline import build
from tests.fakes.scripts import UNITS, clean_files

runner = CliRunner()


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
