"""Every way a run can end, as data (PBH-30): `harness run` and the UI turn
it into their own words."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from harness.core.errors import (
    AdapterError,
    BudgetExceeded,
    ConfigError,
    GateRejected,
    HarnessError,
    PreflightFailed,
    UnusableAnswer,
)
from harness.orchestrator import OrchestratorResult

Kind = Literal[
    "finished",
    "finished_with_warnings",
    "escalation",
    "phase_boundary",
    "usage_limit",
    "budget_reached",
    "rejected_twice",
    "preflight_failed",
    "container_unavailable",
    "call_failed",
    "unusable_answer",
    "project_not_ready",
    "files_changed",
    "invalid_config",
    "harness_error",
    "unexpected_error",
    "project_busy",
    "stopped",
]

EXIT_CODES: dict[Kind, int] = {
    "finished": 0,
    "finished_with_warnings": 4,
    "escalation": 5,
    "phase_boundary": 2,
    "usage_limit": 6,
    "budget_reached": 1,
    "rejected_twice": 1,
    "preflight_failed": 1,
    "container_unavailable": 7,
    "call_failed": 8,
    "unusable_answer": 1,
    "project_not_ready": 7,
    "files_changed": 7,
    "invalid_config": 1,
    "harness_error": 1,
    "unexpected_error": 1,
    "project_busy": 1,
    "stopped": 130,
}


@dataclass(frozen=True)
class RunOutcome:
    kind: Kind
    # the reasons, or the warnings of a run that ended on its own
    messages: list[str] = field(default_factory=list[str])
    completed_stages: list[str] = field(default_factory=list[str])
    error: Exception | None = field(default=None, compare=False)

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.kind]


def outcome_of(result: OrchestratorResult) -> RunOutcome:
    kind: Kind
    match result.halt_reason if result.halted else None:
        case None:
            kind = "finished_with_warnings" if result.warnings else "finished"
        case "usage_limit" | "call_failed" | "escalation" | "phase_boundary" as reason:
            kind = reason
        case "setup_error":
            container = result.problem == "SandboxSetupError"
            kind = "container_unavailable" if container else "project_not_ready"
        case "not_ready":
            kind = "files_changed"
        case _:
            kind = "harness_error"
    return RunOutcome(kind, list(result.warnings), list(result.completed_stages))


def outcome_of_error(error: Exception) -> RunOutcome:
    kind: Kind
    message = str(error)
    match error:
        case BudgetExceeded():
            kind = "budget_reached"
        case GateRejected():
            kind = "rejected_twice"
        case PreflightFailed():
            kind = "preflight_failed"
        case ConfigError():
            kind = "invalid_config"
        case AdapterError():
            kind = "call_failed"
        case UnusableAnswer():
            kind = "unusable_answer"
        case HarnessError():
            kind = "harness_error"
        case _:
            kind = "unexpected_error"
            message = f"{type(error).__name__}: {error}"
    return RunOutcome(kind, [message], error=error)


def execute(
    run: Callable[[], OrchestratorResult], *, passthrough: tuple[type[Exception], ...] = ()
) -> RunOutcome:
    """`run`, with every way it can fail turned into an outcome."""
    try:
        return outcome_of(run())
    except passthrough:
        raise
    except Exception as error:
        return outcome_of_error(error)
