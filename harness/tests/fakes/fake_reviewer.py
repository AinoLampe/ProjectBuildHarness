"""Test-side builders for reviewer outcomes (T-650): scripted
`ReviewFindings` ledgers wrapped in the adapter's real `ReviewResult`."""

from collections.abc import Sequence

from harness.adapters.claude_code import ReviewResult
from harness.adapters.text import TokenUsage
from harness.contracts import Finding, ReviewFindings, Severity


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
