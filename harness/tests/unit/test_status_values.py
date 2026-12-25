"""PBH-66: status compares one run with the limit and shows real progress."""

from pathlib import Path

from typer.testing import CliRunner

from harness.cli import app
from harness.folder import ProjectFolder
from harness.journal import (
    ProgressEntry,
    RunLogEntry,
    append_run_log,
    begin_run,
    read_run_log,
    record_progress,
)
from harness.stages.implement import FINAL_ACCEPTANCE_MARKER
from tests.unit.test_cli import FIXED, seed_project

runner = CliRunner()


def _call(folder: ProjectFolder, cost: float) -> None:
    append_run_log(
        folder,
        RunLogEntry(
            timestamp=FIXED,
            stage="implement",
            provider_or_agent="claude-code",
            model="m",
            prompt_template="t",
            prompt_version="1",
            input_tokens=1,
            output_tokens=1,
            estimated_cost_usd=cost,
            wall_time_s=1.0,
        ),
    )


def _status(tmp_path: Path) -> str:
    result = runner.invoke(app, ["status", "--project", str(tmp_path)])
    assert result.exit_code == 0, result.output
    return result.stdout


def test_the_limit_is_compared_with_the_latest_run_only(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    for costs in ([6.0, 1.0], [5.0], [2.0, 1.0]):
        begin_run()
        for cost in costs:
            _call(folder, cost)

    out = _status(tmp_path)

    assert "Spend (latest run): $3.0000 / $25.0000 cap" in out
    assert "Spend (all runs): $15.0000" in out
    assert "over warn threshold" not in out
    assert len({entry.run for entry in read_run_log(folder)}) == 3


def test_an_old_log_without_runs_is_still_read(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    begin_run()
    _call(folder, 4.0)
    old = folder.journal_run_log.read_text(encoding="utf-8")
    run = read_run_log(folder)[0].run
    folder.journal_run_log.write_text(old.replace(f',"run":"{run}"', ""), encoding="utf-8")

    out = _status(tmp_path)

    assert read_run_log(folder)[0].run is None
    assert "Spend (all runs): $4.0000" in out
    assert "latest run: unknown" in out


def _done(folder: ProjectFolder, unit: str) -> None:
    record_progress(
        folder,
        ProgressEntry(timestamp=FIXED, ticket=unit, summary="done", frozen_version="v1"),
    )


def test_the_implementation_shows_finished_and_all_tickets(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    folder.write_text(folder.spec_tickets_dir / "000-overview.md", "# overview")
    for number in (10, 20):
        folder.write_text(folder.spec_tickets_dir / f"{number:03d}-t.md", "# t\n\n### Epic\nE01\n")

    assert "implement: not started (0 of 2 tickets)" in _status(tmp_path)
    _done(folder, "E01::acceptance")
    _done(folder, "T-010")
    assert "implement: in progress (1 of 2 tickets)" in _status(tmp_path)
    _done(folder, "T-020")
    assert "implement: in progress (2 of 2 tickets)" in _status(tmp_path)
    _done(folder, FINAL_ACCEPTANCE_MARKER)
    assert "implement: finished (2 of 2 tickets)" in _status(tmp_path)
