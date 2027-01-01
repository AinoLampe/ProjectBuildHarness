"""What the review dialogue is about: one unit and its outcome."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from harness.contracts import (
    ResolutionReport,
    ReviewFindings,
)
from harness.stages.review import (
    GateResult,
)


@dataclass(frozen=True)
class RoundContext:
    """What a unit's round>1 prompt builder receives."""

    round_number: int
    max_rounds: int
    ledger: str
    previous_report: str
    human_resolution: str | None


ReviewCallable = Callable[[int, ReviewFindings | None, str, list[Path], str | None], GateResult]


@dataclass(frozen=True)
class DialogueUnit:
    """Everything the review dialogue needs about one unit (a ticket, or — T-670
    — an epic acceptance-test/close unit)."""

    unit_id: str
    ticket_text: str
    first_prompt: str
    round_prompt: Callable[[RoundContext], str]
    review: ReviewCallable
    escalation_kind: str = "review_exhausted"
    # directory whose changes are the unit's changed files (default `src/`)
    watch_dir: Path | None = None
    # findings the unit starts with (the epic gate's pre-check ledger)
    initial_ledger: ReviewFindings | None = None
    # the automated checks alone: whether they pass now (PBH-45)
    checks_pass: Callable[[], bool] | None = None


@dataclass(frozen=True)
class DialogueOutcome:
    report: ResolutionReport | None
    summary: str
    rounds: int
