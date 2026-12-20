"""Thread-safety of the journal and the budget guard (PBH-7)."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness.budget import BudgetGuard
from harness.core.errors import BudgetExceeded
from harness.folder import ProjectFolder
from harness.journal import (
    DecisionRecord,
    EscalationRecord,
    ProgressEntry,
    RunLogEntry,
    append_run_log,
    read_decisions,
    read_escalations,
    read_progress,
    read_run_log,
    record_decision,
    record_escalation,
    record_progress,
)

FIXED = datetime(2026, 1, 1, tzinfo=UTC)
WORKERS = 8
PER_WORKER = 25


def _folder(tmp_path: Path) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.journal_dir.mkdir(parents=True, exist_ok=True)
    return folder


def _hammer(work: Callable[[int], None]) -> None:
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(work, w) for w in range(WORKERS)]
        for future in futures:
            future.result()


def test_concurrent_progress_entries_are_neither_lost_nor_duplicated(tmp_path: Path) -> None:
    folder = _folder(tmp_path)

    def work(worker: int) -> None:
        for i in range(PER_WORKER):
            record_progress(
                folder, ProgressEntry(timestamp=FIXED, ticket=f"T-{worker}-{i}", summary="ok")
            )

    _hammer(work)
    tickets = [e.ticket for e in read_progress(folder)]
    assert len(tickets) == WORKERS * PER_WORKER
    assert len(set(tickets)) == WORKERS * PER_WORKER


def test_concurrent_decisions_and_escalations_are_all_recorded(tmp_path: Path) -> None:
    folder = _folder(tmp_path)

    def work(worker: int) -> None:
        for i in range(PER_WORKER):
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=FIXED,
                    ticket=f"T-{worker}",
                    conflict=f"c{i}",
                    resolution="r",
                    reasoning="why",
                ),
            )
            record_escalation(
                folder,
                EscalationRecord(
                    timestamp=FIXED, kind="review_exhausted", ticket=f"T-{worker}-{i}", context="x"
                ),
            )

    _hammer(work)
    assert len(read_decisions(folder)) == WORKERS * PER_WORKER
    assert len(read_escalations(folder)) == WORKERS * PER_WORKER
    markdown = folder.journal_decisions_md.read_text(encoding="utf-8")
    assert markdown.count("**Conflict:**") == WORKERS * PER_WORKER


def test_concurrent_run_log_lines_stay_whole(tmp_path: Path) -> None:
    folder = _folder(tmp_path)

    def work(worker: int) -> None:
        for i in range(PER_WORKER):
            append_run_log(
                folder,
                RunLogEntry(
                    timestamp=FIXED,
                    stage="implement",
                    provider_or_agent="claude-code",
                    model="m",
                    prompt_template=f"{worker}-{i}",
                    prompt_version="-",
                    input_tokens=1,
                    output_tokens=1,
                    estimated_cost_usd=0.0,
                    wall_time_s=0.0,
                ),
            )

    _hammer(work)
    entries = read_run_log(folder)  # raises if any line is torn
    assert len({e.prompt_template for e in entries}) == WORKERS * PER_WORKER


def test_budget_records_are_atomic_and_warn_exactly_once() -> None:
    guard = BudgetGuard(max_usd_per_run=1000.0, warn_at_usd=10.0)
    warnings: list[bool] = []

    def work(worker: int) -> None:
        for _ in range(PER_WORKER):
            warnings.append(guard.record_direct_cost(f"w{worker}", 0.5).warned)

    _hammer(work)
    assert guard.total_spent_usd == pytest.approx(WORKERS * PER_WORKER * 0.5)
    assert warnings.count(True) == 1


def test_budget_is_never_overshot_by_concurrent_reservations() -> None:
    guard = BudgetGuard(max_usd_per_run=10.0, warn_at_usd=5.0)
    started: list[str] = []

    def work(worker: int) -> None:
        key = f"session-{worker}"
        try:
            guard.reserve(key, 3.0)
        except BudgetExceeded:
            return
        started.append(key)
        guard.record_direct_cost(key, 3.0)  # realised cost equals the reservation
        guard.release(key)

    _hammer(work)
    assert len(started) == 3  # 3 * 3.0 <= 10.0 < 4 * 3.0
    assert guard.total_spent_usd <= 10.0


def test_reservation_arithmetic_and_release() -> None:
    guard = BudgetGuard(max_usd_per_run=10.0, warn_at_usd=5.0)
    guard.reserve("a", 6.0)
    assert guard.reserved_usd == 6.0
    with pytest.raises(BudgetExceeded, match="cannot start b"):
        guard.reserve("b", 5.0)
    guard.reserve("a", 4.0)  # re-reserving a key replaces it
    guard.reserve("b", 5.0)
    guard.release("a")
    guard.release("a")  # idempotent
    assert guard.reserved_usd == 5.0
    guard.reserve("c", 5.0)
    assert guard.total_spent_usd == 0.0


def test_spend_plus_reservations_count_against_the_cap() -> None:
    guard = BudgetGuard(max_usd_per_run=10.0, warn_at_usd=5.0)
    guard.record_direct_cost("done", 7.0)
    with pytest.raises(BudgetExceeded):
        guard.reserve("next", 3.5)
    guard.reserve("next", 3.0)
