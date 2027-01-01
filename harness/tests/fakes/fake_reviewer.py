"""Test-side builders for reviewer outcomes (T-650): scripted
`ReviewFindings` ledgers wrapped in the adapter's real `ReviewResult`."""

from collections.abc import Sequence
from pathlib import Path

from harness.adapters.claude_code import ReviewResult
from harness.adapters.text import TokenUsage
from harness.contracts import Finding, ReviewFindings, Severity
from tests.fakes.sandbox import ScriptedSandbox


def ledger(
    *findings: Finding, verdict: str | None = None, round_number: int = 1, summary: str = ""
) -> ReviewFindings:
    resolved = verdict or (
        "changes_requested"
        if any(f.is_unresolved and f.severity != "nit" for f in findings)
        else "pass"
    )
    return ReviewFindings(
        round=round_number,
        verdict="pass" if resolved == "pass" else "changes_requested",
        findings=list(findings),
        summary=summary,
    )


def finding(
    id_: str = "F-001",
    severity: Severity = "major",
    description: str = "needs work",
    *,
    status: str = "open",
    location: str = "src/x.py:1",
    note: str = "",
) -> Finding:
    return Finding.model_validate(
        {
            "id": id_,
            "severity": severity,
            "description": description,
            "location": location,
            "required_action": "fix it",
            "status": status,
            "note": note,
        }
    )


def review_result(
    passed: bool = True,
    reasons: Sequence[str] = (),
    usage: TokenUsage = TokenUsage(0, 0),  # noqa: B008
    cost_usd: float = 0.0,
) -> ReviewResult:
    """Build a `ReviewResult`; `reasons` become open findings (`minor` when passing, else `major`)
    (`F-001`, ...) whose descriptions are the given strings."""
    severity: Severity = "minor" if passed else "major"
    findings = [finding(f"F-{i:03d}", severity, reason) for i, reason in enumerate(reasons, 1)]
    return ReviewResult(
        findings=ReviewFindings(
            verdict="pass" if passed else "changes_requested", findings=findings
        ),
        usage=usage,
        cost_usd=cost_usd,
    )


class ScriptedReviewer:
    """Returns `script` in order, then passes (or repeats the last verdict with
    `repeat_last`), and records what every call was given."""

    def __init__(self, script: Sequence[ReviewResult] = (), *, repeat_last: bool = False) -> None:
        self._script = list(script)
        self._repeat_last = repeat_last
        self.tickets: list[str] = []
        self.prompts: list[str] = []
        self.diff_paths_calls: list[list[Path]] = []
        self.objective_results_calls: list[str] = []
        self.review_calls: list[tuple[str, list[Path], str, str, str]] = []

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        self.tickets.append(ticket)
        self.prompts.append(prompt)
        self.diff_paths_calls.append(diff_paths)
        self.objective_results_calls.append(objective_results)
        self.review_calls.append((ticket, diff_paths, criteria, objective_results, prompt))
        if not self._script:
            if self._repeat_last:
                raise IndexError("no verdict was scripted for this review")
            return review_result(passed=True)
        if self._repeat_last and len(self._script) == 1:
            return self._script[0]
        return self._script.pop(0)


class FakeReviewerAdapter(ScriptedReviewer):
    """Returns `verdicts` in order and then the last one again."""

    def __init__(
        self, verdicts: Sequence[ReviewResult] = (), *, verdict: ReviewResult | None = None
    ) -> None:
        super().__init__(verdicts if verdict is None else [verdict], repeat_last=True)
        self.run_was_called = False

    def run(self, *args: object, **kwargs: object) -> None:
        self.run_was_called = True
        raise AssertionError("the review gate must never call adapter.run()")

    @property
    def calls(self) -> list[str]:
        """The unit of every call, in order."""
        return self.tickets


class AlwaysPassReviewer(ScriptedReviewer):
    """Passes every review."""

    def __init__(self) -> None:
        super().__init__()

    @property
    def calls(self) -> int:
        return len(self.tickets)


class UnitReviewer(ScriptedReviewer):
    """Passes everything except the units in `failing`. With a `sandbox`, it
    notes how many commands had run by each review."""

    def __init__(
        self, sandbox: ScriptedSandbox | None = None, *, failing: set[str] | None = None
    ) -> None:
        super().__init__()
        self.sandbox = sandbox
        self.failing = failing or set()
        self.command_counts: list[int] = []

    @property
    def calls(self) -> list[str]:
        """The unit of every call, in order."""
        return self.tickets

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        result = super().review(ticket, diff_paths, criteria, objective_results, prompt)
        if self.sandbox is not None:
            self.command_counts.append(len(self.sandbox.commands))
        if ticket in self.failing:
            return review_result(passed=False, reasons=["not good enough"])
        return result


class DriftReviewer:
    """Passes every unit; the final check reports a missing page."""

    def __init__(self, missing: bool = True) -> None:
        self.missing = missing
        self.final_prompts: list[str] = []
        self.units: list[str] = []

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        self.units.append(ticket)
        findings: list[Finding] = []
        if ticket == "__final_acceptance__":
            self.final_prompts.append(prompt)
            if self.missing:
                findings = [
                    Finding(id="F-001", severity="major", location="R-001", description="no page")
                ]
        verdict = "changes_requested" if findings else "pass"
        return ReviewResult(
            findings=ReviewFindings(verdict=verdict, findings=findings), usage=TokenUsage(0, 0)
        )
