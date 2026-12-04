"""Behavioural tests for the structured review contracts (T-650)."""

import pytest
from pydantic import ValidationError

from harness.contracts import (
    EscalationProposals,
    Finding,
    Proposal,
    ReviewFindings,
    parse_structured,
    synthetic_objective_findings,
)
from harness.stages.review import ObjectiveResult, render_ledger
from tests.fakes.fake_reviewer import finding, ledger

BLOCKING = {"blocker", "major"}


def test_a_pass_with_an_open_minor_stands() -> None:
    result = ledger(finding("F-001", "minor"), verdict="pass").validate_verdict(BLOCKING)
    assert result.verdict == "pass"


def test_a_pass_with_an_open_major_is_downgraded_with_a_note() -> None:
    result = ledger(finding("F-001", "major"), verdict="pass").validate_verdict(BLOCKING)
    assert result.verdict == "changes_requested"
    assert "F-001" in result.summary and "downgraded" in result.summary


def test_a_pass_with_a_declined_rejected_blocker_is_downgraded() -> None:
    result = ledger(finding("F-009", "blocker", status="declined_rejected"), verdict="pass")
    assert result.validate_verdict(BLOCKING).verdict == "changes_requested"


def test_resolved_and_accepted_findings_do_not_block_a_pass() -> None:
    result = ledger(
        finding("F-001", "blocker", status="resolved"),
        finding("F-002", "major", status="declined_accepted"),
        verdict="pass",
    )
    assert result.validate_verdict(BLOCKING).verdict == "pass"


def test_blocking_severities_are_configurable() -> None:
    result = ledger(finding("F-001", "minor"), verdict="pass")
    assert result.validate_verdict({"minor"}).verdict == "changes_requested"


def test_invalid_severity_or_status_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Finding.model_validate({"id": "F-1", "severity": "huge", "description": "d"})
    with pytest.raises(ValidationError):
        Finding.model_validate(
            {"id": "F-1", "severity": "major", "description": "d", "status": "wontfix"}
        )


def test_proposals_need_at_least_two_entries() -> None:
    one = {"proposals": [{"id": 1, "title": "t", "description": "d"}]}
    with pytest.raises(ValidationError):
        EscalationProposals.model_validate(one)
    two = EscalationProposals(
        proposals=[
            Proposal(id=1, title="a", description="x", action="waive", finding_ids=["F-001"]),
            Proposal(id=2, title="b", description="y"),
        ]
    )
    assert two.proposals[1].action == "other"


def test_synthetic_findings_are_one_blocker_per_failing_check() -> None:
    objective = ObjectiveResult(
        tests_passed=False,
        lint_passed=True,
        format_passed=False,
        types_passed=True,
        output="all output",
        details={"tests": "1 failed: test_x", "format": "would reformat a.py"},
    )
    findings = synthetic_objective_findings(objective)
    assert [f.id for f in findings] == ["F-OBJ-1", "F-OBJ-2"]
    assert all(f.severity == "blocker" for f in findings)
    assert "1 failed: test_x" in findings[0].description
    assert "would reformat" in findings[1].description


def test_review_findings_round_trip_through_parse_structured() -> None:
    original = ledger(finding("F-001"), summary="s")
    parsed = parse_structured(original.model_dump_json(), ReviewFindings)
    assert parsed == original


def test_render_ledger_lists_ids_status_and_notes_and_is_empty_for_round_one() -> None:
    assert "round 1" in render_ledger(None)
    text = render_ledger(ledger(finding("F-004", "major", status="declined_rejected", note="no")))
    assert "F-004" in text and "declined_rejected" in text and "note: no" in text
