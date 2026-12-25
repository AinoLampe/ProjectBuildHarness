"""Per-ticket review gate (concept §10.3): a ticket is complete only when
automated checks are green **and** an independent, fresh-session LLM
reviewer confirms it. Driven by the orchestrator — the implementer never
calls this, and never assembles the reviewer's prompt (principle §1.7).

`run_review_gate` is `async` so v0 can `await` it sequentially and v2 can
`asyncio.gather()` independent tickets without any refactor. The reviewer
adapter (`ClaudeCodeAdapter.review`, T-140) is itself synchronous; see
DECISIONS.md (T-200) for why this function awaits it via
`asyncio.to_thread` rather than retrofitting T-140.
"""

import asyncio
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from harness.contracts import (
    DEFAULT_BLOCKING_SEVERITIES,
    CheckCommands,
    Finding,
    ReviewFindings,
    Severity,
    synthetic_objective_findings,
)
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.sandbox import CommandResult

_HEADING_RE = re.compile(r"^(#{2,6}|#(?=\s))\s*(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"\s*(```[^`]*|~~~.*)$")  # not an inline ```span```
# sections that follow the criteria even when written at a deeper level; the
# harness renders `Epic` first after the body (`render_ticket_md`)
_TICKET_SECTIONS = frozenset({"creates/changes", "out of scope", "epic"})


def _extract_acceptance_criteria(ticket_text: str) -> str:
    """Pull just the 'Acceptance criteria' section out of the ticket, so
    the reviewer prompt can highlight the objective pass/fail bar
    separately from the ticket's full context (T-550). Deeper headings
    belong to the section (PBH-52)."""
    section: list[str] = []
    level = 0  # of the criteria heading, once found
    fenced = False
    for line in ticket_text.splitlines():
        heading = None if fenced else _HEADING_RE.match(line)
        if _FENCE_RE.match(line):
            fenced = not fenced
        if heading is not None:
            depth, title = len(heading[1]), heading[2].rstrip(":").lower()
            if level and (depth <= level or (depth <= 3 and title in _TICKET_SECTIONS)):
                break
            if not level and depth >= 2 and title == "acceptance criteria":
                level = depth
                continue
        if level:
            section.append(line)
    return "\n".join(section).strip() or "(no explicit Acceptance criteria section found)"


def render_changed_files(paths: list[Path]) -> str:
    """One line per changed file; a deleted one says so (PBH-54). A relative
    path, taken from an implementer's report, is listed as it is."""
    return "\n".join(
        f"{path} (deleted)" if path.is_absolute() and not os.path.lexists(path) else str(path)
        for path in paths
    )


class SandboxLike(Protocol):
    def run(self, command: list[str]) -> CommandResult: ...


class ReviewerVerdictLike(Protocol):
    @property
    def passed(self) -> bool: ...

    @property
    def reasons(self) -> list[str]: ...

    @property
    def findings(self) -> ReviewFindings: ...


class ReviewerAdapter(Protocol):
    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewerVerdictLike: ...


@dataclass(frozen=True)
class ObjectiveResult:
    tests_passed: bool
    lint_passed: bool
    format_passed: bool
    types_passed: bool
    output: str
    # per-check output (keys: tests/lint/format/types), for synthetic findings
    details: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def all_passed(self) -> bool:
        return self.tests_passed and self.lint_passed and self.format_passed and self.types_passed


@dataclass(frozen=True)
class GateResult:
    passed: bool
    objective: ObjectiveResult
    llm_verdict: ReviewerVerdictLike | None
    reasons: list[str]
    findings: ReviewFindings | None = None


_PYTHON_DEFAULTS = CheckCommands(
    test=["pytest"],
    lint=["ruff", "check", "."],
    format=["ruff", "format", "--check", "."],
    types=["pyright"],
)


# the most characters of one check's output that go into a prompt (PBH-49)
MAX_CHECK_OUTPUT_CHARS = 20_000


def _end(text: str, limit: int) -> str:
    cut = len(text) - limit
    if cut <= 0:
        return text
    return f"[... {cut} characters of output cut ...]\n{text[-limit:]}"


def clip_output(stdout: str, stderr: str = "") -> str:
    """One check's output for a prompt, limited to the end of each stream,
    where test runners summarise the failures. A noisy `stderr` takes at most
    half, so it cannot push that summary out."""
    half = MAX_CHECK_OUTPUT_CHARS // 2
    for_stderr = min(len(stderr), max(half, MAX_CHECK_OUTPUT_CHARS - len(stdout)))
    return _end(stdout, MAX_CHECK_OUTPUT_CHARS - for_stderr) + (
        _end(stderr, for_stderr) if stderr else ""
    )


def run_objective_checks(
    sandbox: SandboxLike, test_paths: list[str], checks: CheckCommands | None = None
) -> ObjectiveResult:
    """Run the project's automated checks in a fixed order: tests (with the
    ticket's paths appended per `test_scope_style`), lint, format, types.
    `checks=None` runs the Python defaults — exactly the pre-T-700 commands;
    otherwise the declared commands, skipping empty ones (reported as passed
    with "(not declared)", T-700)."""
    declared = checks or _PYTHON_DEFAULTS
    test_command = list(declared.test)
    if declared.test_scope_style == "append_paths":
        test_command += test_paths

    plan = (
        ("tests", test_command),
        ("lint", list(declared.lint)),
        ("format", list(declared.format)),
        ("types", list(declared.types)),
    )
    passed: dict[str, bool] = {}
    details: dict[str, str] = {}
    blocks: list[str] = []
    for name, command in plan:
        if not command:
            passed[name] = True
            details[name] = "(not declared)"
            blocks.append(f"$ {name}: (not declared)")
            continue
        result = sandbox.run(command)
        passed[name] = result.exit_code == 0
        details[name] = clip_output(result.stdout, result.stderr)
        blocks.append(f"$ {' '.join(command)}\n{details[name]}")

    return ObjectiveResult(
        tests_passed=passed["tests"],
        lint_passed=passed["lint"],
        format_passed=passed["format"],
        types_passed=passed["types"],
        output="\n".join(blocks),
        details=details,
    )


def run_epic_gate_checks(
    sandbox: SandboxLike, e2e_dir: str | None, checks: CheckCommands | None = None
) -> ObjectiveResult:
    """The epic gate's objective checks (T-670): the epic's activated
    end-to-end tests first (when it has any), then the full suite with the
    linters — both must be green. `e2e_dir` is a path relative to the project
    root, or `None` when the epic has no acceptance tests. A declared
    `e2e_test` command runs the end-to-end tests on its own (T-700); otherwise
    `test` runs with the e2e directory appended."""
    results: list[ObjectiveResult] = []
    if e2e_dir:
        if checks is not None and checks.e2e_test:
            e2e_only = CheckCommands(test=checks.e2e_test, test_scope_style="none")
            results.append(run_objective_checks(sandbox, [], e2e_only))
        else:
            results.append(run_objective_checks(sandbox, [e2e_dir], checks))
    results.append(run_objective_checks(sandbox, [], checks))
    details: dict[str, str] = {}
    for result in results:
        for key, text in result.details.items():
            details[key] = details.get(key, "") + text
    return ObjectiveResult(
        tests_passed=all(r.tests_passed for r in results),
        lint_passed=all(r.lint_passed for r in results),
        format_passed=all(r.format_passed for r in results),
        types_passed=all(r.types_passed for r in results),
        output="\n".join(r.output for r in results),
        details=details,
    )


_SKIPPED_OBJECTIVE = ObjectiveResult(
    tests_passed=True,
    lint_passed=True,
    format_passed=True,
    types_passed=True,
    output="(automated checks skipped: implementation.review.require_tests_green=false)",
)


async def run_review_gate(
    *,
    ticket_id: str,
    ticket_text: str,
    test_paths: list[str],
    changed_paths: list[Path],
    sandbox: SandboxLike,
    adapter: ReviewerAdapter,
    prompt_version: str = DEFAULT_TEMPLATE_VERSION,
    template_dir: Path | None = None,
    require_tests_green: bool = True,
    require_llm_review: bool = True,
    concept_path: str = "",
    guidelines_path: str = "",
    round_number: int = 1,
    prior_findings: ReviewFindings | None = None,
    resolution_report: str = "",
    blocking_severities: set[Severity] | None = None,
    checks: CheckCommands | None = None,
    decision: str | None = None,
) -> GateResult:
    """`require_tests_green`/`require_llm_review` (T-400) let a project
    configure the gate down to just one signal — the harness still
    considers both "on" the trustworthy default and never enables either
    from within this function; the caller decides and is responsible for
    surfacing it if both end up `False` (a ticket that ships with no
    verification at all)."""
    blocking: set[Severity] = (
        set(blocking_severities)
        if blocking_severities is not None
        else set(DEFAULT_BLOCKING_SEVERITIES)
    )
    if require_tests_green:
        objective = run_objective_checks(sandbox, test_paths, checks)
        if not objective.all_passed:
            return GateResult(
                passed=False,
                objective=objective,
                llm_verdict=None,
                reasons=["automated checks (tests/lint/format/types) failed; reviewer not invoked"],
                findings=ReviewFindings(
                    round=round_number,
                    verdict="changes_requested",
                    findings=synthetic_objective_findings(objective),
                    summary="objective checks failed; reviewer not invoked",
                ),
            )
    else:
        objective = _SKIPPED_OBJECTIVE

    if not require_llm_review:
        return GateResult(
            passed=True,
            objective=objective,
            llm_verdict=None,
            reasons=["LLM review skipped: implementation.review.require_llm_review=false"],
        )

    prompt = render_prompt(
        "review_gate",
        prompt_version,
        {
            "ticket_text": ticket_text,
            "acceptance_criteria": _extract_acceptance_criteria(ticket_text),
            "changed_files": render_changed_files(changed_paths) or "(no files changed)",
            "objective_results": objective.output,
            "concept_path": concept_path,
            "guidelines_path": guidelines_path,
            "round_number": str(round_number),
            "prior_findings": render_ledger(prior_findings),
            "resolution_report": resolution_report or "(no resolution report — first round)",
            "blocking_severities": ", ".join(sorted(blocking)),
        },
        template_dir=template_dir,
    )
    prompt += _decision_section(decision)

    return await _call_reviewer(
        adapter,
        unit_id=ticket_id,
        criteria=ticket_text,
        changed_paths=changed_paths,
        objective=objective,
        prompt=prompt,
        round_number=round_number,
        blocking=blocking,
        prior=prior_findings,
    )


def _decision_section(decision: str | None) -> str:
    """The user's answer to an escalation, as the reviewer reads it (PBH-45)."""
    if decision is None:
        return ""
    return (
        "\n\n## Decision of the user (binding)\n"
        f"{decision}\n\n"
        "Judge the work by this decision. Do not raise again what it settles. It does not "
        "excuse failed tests, lint or type checks."
    )


# findings the harness creates itself, anew each round, from what it checks
_HARNESS_FINDINGS = ("F-OBJ-", "F-RPT-")


def _unanswered(prior: ReviewFindings | None, answer: ReviewFindings) -> list[Finding]:
    """The open findings of the previous round the reviewer gave no status for.
    They stay open: silence does not resolve anything (PBH-48)."""
    if prior is None:
        return []
    answered = {f.id for f in answer.findings}
    note = f"the reviewer gave no status for this finding in round {answer.round}"
    return [
        f.model_copy(update={"status": "open", "note": f"{f.note}; {note}" if f.note else note})
        for f in prior.unresolved()
        if f.id not in answered and not f.id.startswith(_HARNESS_FINDINGS)
    ]


async def _call_reviewer(
    adapter: ReviewerAdapter,
    *,
    unit_id: str,
    criteria: str,
    changed_paths: list[Path],
    objective: ObjectiveResult,
    prompt: str,
    round_number: int,
    blocking: set[Severity],
    extra_findings: list[Finding] | None = None,
    prior: ReviewFindings | None = None,
) -> GateResult:
    verdict = await asyncio.to_thread(
        adapter.review, unit_id, changed_paths, criteria, objective.output, prompt
    )
    ledger = verdict.findings.model_copy(update={"round": round_number})
    ledger = ledger.model_copy(update={"findings": [*ledger.findings, *_unanswered(prior, ledger)]})
    if extra_findings:
        known = {f.id for f in ledger.findings}
        ledger = ledger.model_copy(
            update={
                "findings": [*ledger.findings, *(f for f in extra_findings if f.id not in known)]
            }
        )
    ledger = ledger.validate_verdict(blocking)
    return GateResult(
        passed=ledger.verdict == "pass",
        objective=objective,
        llm_verdict=verdict,
        reasons=verdict.reasons,
        findings=ledger,
    )


async def run_epic_review(
    *,
    mode: str,
    unit_id: str,
    epic_text: str,
    unit_context: str,
    changed_paths: list[Path],
    objective: ObjectiveResult,
    adapter: ReviewerAdapter,
    prompt_version: str = DEFAULT_TEMPLATE_VERSION,
    template_dir: Path | None = None,
    require_llm_review: bool = True,
    concept_path: str = "",
    guidelines_path: str = "",
    round_number: int = 1,
    prior_findings: ReviewFindings | None = None,
    resolution_report: str = "",
    blocking_severities: set[Severity] | None = None,
    extra_findings: list[Finding] | None = None,
    decision: str | None = None,
) -> GateResult:
    """One review of an epic unit (T-670), `mode` being `acceptance-test`
    (the pending e2e tests) or `close` (the finished epic). Red objective
    checks yield synthetic `F-OBJ` findings and no reviewer turn;
    `extra_findings` (e.g. a green acceptance baseline) are always part of
    the resulting ledger and of what the reviewer is shown."""
    blocking: set[Severity] = (
        set(blocking_severities)
        if blocking_severities is not None
        else set(DEFAULT_BLOCKING_SEVERITIES)
    )
    extras = list(extra_findings or [])
    if not objective.all_passed:
        return GateResult(
            passed=False,
            objective=objective,
            llm_verdict=None,
            reasons=["epic objective checks failed; reviewer not invoked"],
            findings=ReviewFindings(
                round=round_number,
                verdict="changes_requested",
                findings=[*synthetic_objective_findings(objective), *extras],
                summary="objective checks failed; reviewer not invoked",
            ),
        )
    if not require_llm_review:
        verdict = "changes_requested" if extras else "pass"
        return GateResult(
            passed=not extras,
            objective=objective,
            llm_verdict=None,
            reasons=["LLM review skipped: implementation.review.require_llm_review=false"],
            findings=ReviewFindings(round=round_number, verdict=verdict, findings=extras),
        )
    shown_prior = (
        prior_findings.model_copy(update={"findings": [*prior_findings.findings, *extras]})
        if prior_findings is not None
        else (
            ReviewFindings(round=round_number, verdict="changes_requested", findings=extras)
            if extras
            else None
        )
    )
    prompt = render_prompt(
        "epic_review",
        prompt_version,
        {
            "mode": mode,
            "epic_text": epic_text,
            "unit_context": unit_context,
            "changed_files": render_changed_files(changed_paths) or "(none reported)",
            "objective_results": objective.output,
            "concept_path": concept_path,
            "guidelines_path": guidelines_path,
            "round_number": str(round_number),
            "prior_findings": render_ledger(shown_prior),
            "resolution_report": resolution_report or "(no resolution report — first round)",
            "blocking_severities": ", ".join(sorted(blocking)),
        },
        template_dir=template_dir,
    )
    prompt += _decision_section(decision)
    return await _call_reviewer(
        adapter,
        unit_id=unit_id,
        criteria=epic_text,
        changed_paths=changed_paths,
        objective=objective,
        prompt=prompt,
        round_number=round_number,
        blocking=blocking,
        extra_findings=extras,
        prior=prior_findings,
    )


def render_ledger(ledger: ReviewFindings | None) -> str:
    """The findings ledger as prompt text; empty for round 1."""
    if ledger is None or not ledger.findings:
        return "(none — this is round 1 or the prior round raised no findings)"
    lines: list[str] = []
    for finding in ledger.findings:
        lines.append(
            f"- {finding.id} [{finding.severity}] status={finding.status} "
            f"({finding.category}) {finding.location or '-'}: {finding.description} "
            f"=> {finding.required_action or '-'}"
            + (f" (note: {finding.note})" if finding.note else "")
        )
    return "\n".join(lines)


def report_finding(index: int, description: str) -> Finding:
    """A synthetic `F-RPT-N` finding for a missing or invalid report/ledger."""
    return Finding(
        id=f"F-RPT-{index}",
        severity="major",
        category="other",
        description=description,
        required_action="produce the required structured output",
    )
