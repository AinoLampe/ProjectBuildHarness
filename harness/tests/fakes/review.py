"""Run a review from loose arguments, as the tests name them."""

from typing import Any

from harness.stages.review import (
    GateResult,
    ObjectiveResult,
    ReviewRequest,
    run_epic_review,
    run_review_gate,
)


def review_ticket(**given: Any) -> GateResult:
    checks = {
        name: given.pop(name)
        for name in ("test_paths", "checks", "require_tests_green")
        if name in given
    }
    sandbox = given.pop("sandbox")
    request = ReviewRequest(unit_id=given.pop("ticket_id"), text=given.pop("ticket_text"), **given)
    return run_review_gate(request, sandbox, **checks)


def review_epic(**given: Any) -> GateResult:
    objective: ObjectiveResult = given.pop("objective")
    epic = {
        name: given.pop(name)
        for name in ("mode", "unit_context", "extra_findings")
        if name in given
    }
    request = ReviewRequest(text=given.pop("epic_text"), **given)
    return run_epic_review(request, objective, **epic)
