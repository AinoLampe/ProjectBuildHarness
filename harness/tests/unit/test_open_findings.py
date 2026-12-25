"""PBH-48: an open finding does not disappear because the reviewer is silent."""

import asyncio
from pathlib import Path

import pytest

from harness.adapters.claude_code import ReviewResult
from harness.adapters.coding import TokenUsage
from harness.contracts import ReviewFindings
from harness.stages.review import (
    ObjectiveResult,
    render_ledger,
    report_finding,
    run_epic_review,
    run_review_gate,
)
from tests.fakes.fake_parallel import RootSandbox
from tests.fakes.fake_reviewer import finding

_GREEN = ObjectiveResult(
    tests_passed=True, lint_passed=True, format_passed=True, types_passed=True, output="ok"
)


class Silent:
    """Says `pass` and lists nothing."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        self.prompts.append(prompt)
        return ReviewResult(findings=ReviewFindings(verdict="pass"), usage=TokenUsage(0, 0))


def _review(unit: str, tmp_path: Path, prior: ReviewFindings) -> ReviewFindings:
    if unit == "ticket":
        gate = run_review_gate(
            ticket_id="T-010",
            ticket_text="x",
            test_paths=[],
            changed_paths=[],
            sandbox=RootSandbox(tmp_path),
            adapter=Silent(),
            round_number=2,
            prior_findings=prior,
        )
    else:
        gate = run_epic_review(
            mode=unit,
            unit_id=f"E01::{unit}",
            epic_text="x",
            unit_context="",
            changed_paths=[],
            objective=_GREEN,
            adapter=Silent(),
            round_number=2,
            prior_findings=prior,
        )
    result = asyncio.run(gate)
    assert result.findings is not None
    assert result.passed is (result.findings.verdict == "pass")
    return result.findings


_UNITS = pytest.mark.parametrize("unit", ["ticket", "close", "acceptance-test"])


@_UNITS
@pytest.mark.parametrize("status", ["open", "declined_rejected"])
def test_a_missing_blocker_stays_open(tmp_path: Path, unit: str, status: str) -> None:
    lost = finding("F-001", "blocker", "no auth").model_copy(update={"status": status})
    prior = ReviewFindings(verdict="changes_requested", findings=[lost])

    ledger = _review(unit, tmp_path, prior)

    assert ledger.verdict == "changes_requested"
    assert [(f.id, f.status) for f in ledger.findings] == [("F-001", "open")]
    assert "gave no status for this finding in round 2" in render_ledger(ledger)


@_UNITS
def test_a_missing_minor_finding_is_kept_without_blocking(tmp_path: Path, unit: str) -> None:
    prior = ReviewFindings(verdict="pass", findings=[finding("F-001", "minor", "naming")])

    ledger = _review(unit, tmp_path, prior)

    assert ledger.verdict == "pass"
    assert [f.id for f in ledger.unresolved()] == ["F-001"]


@_UNITS
def test_harness_findings_and_closed_findings_are_not_carried(tmp_path: Path, unit: str) -> None:
    closed = finding("F-001", "blocker", "x").model_copy(update={"status": "resolved"})
    failed_check = finding("F-OBJ-1", "blocker", "tests failed")
    prior = ReviewFindings(
        verdict="changes_requested",
        findings=[closed, failed_check, report_finding(1, "no report")],
    )

    assert _review(unit, tmp_path, prior).findings == []


def test_the_next_prompt_names_the_findings_without_a_status(tmp_path: Path) -> None:
    lost = finding("F-001", "blocker", "no auth").model_copy(update={"note": "decline rejected"})
    first = _review(
        "ticket", tmp_path, ReviewFindings(verdict="changes_requested", findings=[lost])
    )
    reviewer = Silent()

    asyncio.run(
        run_review_gate(
            ticket_id="T-010",
            ticket_text="x",
            test_paths=[],
            changed_paths=[],
            sandbox=RootSandbox(tmp_path),
            adapter=reviewer,
            round_number=3,
            prior_findings=first,
        )
    )

    note = "decline rejected; the reviewer gave no status for this finding in round 2"
    assert note in reviewer.prompts[0]
