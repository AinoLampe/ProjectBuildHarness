"""PBH-66: status compares one run with the limit and shows real progress."""

from datetime import timedelta
from pathlib import Path

from typer.testing import CliRunner

from harness.build_plan import current_unit_bases
from harness.cli import app
from harness.folder import ProjectFolder
from harness.journal import (
    EscalationRecord,
    ProgressEntry,
    RunLogEntry,
    append_run_log,
    begin_run,
    read_run_log,
    record_escalation,
    record_progress,
)
from harness.stages.implement import FINAL_ACCEPTANCE_MARKER
from tests.fakes.projects import seed_project
from tests.fakes.scripts import FIXED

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
    _done(folder, "E01::acceptance-test")
    _done(folder, "T-010")
    assert "implement: in progress (1 of 2 tickets)" in _status(tmp_path)
    _done(folder, "T-020")
    assert "implement: in progress (2 of 2 tickets)" in _status(tmp_path)
    _done(folder, FINAL_ACCEPTANCE_MARKER)
    assert "implement: finished (2 of 2 tickets)" in _status(tmp_path)


def test_a_stale_or_contested_final_check_is_not_finished(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    ticket = folder.spec_tickets_dir / "010-t.md"
    folder.write_text(ticket, "# t\n\n### Epic\nE01\n")
    bases, _plain = current_unit_bases(folder)
    for unit in ("T-010", FINAL_ACCEPTANCE_MARKER):
        record_progress(
            folder,
            ProgressEntry(
                timestamp=FIXED,
                ticket=unit,
                summary="done",
                frozen_version="v1",
                rounds=1,
                basis=bases[unit],
            ),
        )
    assert "implement: finished (1 of 1 tickets)" in _status(tmp_path)

    record_escalation(
        folder,
        EscalationRecord(
            timestamp=FIXED + timedelta(hours=1),
            kind="drift",
            ticket=None,
            context="differs",
            resolution="add tickets",
        ),
    )
    assert "implement: in progress (1 of 1 tickets)" in _status(tmp_path)

    folder.write_text(ticket, "# t changed\n\n### Epic\nE01\n")
    assert "implement: in progress (0 of 1 tickets)" in _status(tmp_path)

    folder.write_text(ticket, "# no epic section")
    out = _status(tmp_path)
    assert "implement: unknown" in out and "Decisions:" in out
