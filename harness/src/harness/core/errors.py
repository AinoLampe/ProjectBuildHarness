"""Typed exception hierarchy. Every error the harness raises descends from
`HarnessError` so callers can catch the harness's own failures specifically,
never bare `Exception` (guidelines §3)."""


class HarnessError(Exception):
    """Base class for every error the harness raises deliberately."""


class ConfigError(HarnessError):
    """Raised when `harness.config.yaml` is missing, malformed, or invalid."""


class FolderError(HarnessError):
    """Raised on illegal or failed project-folder access."""


class StageError(HarnessError):
    """Raised when a stage fails to produce its declared outputs."""


class UnusableAnswer(StageError):
    """A text answer of the model that could not be read in the expected
    format, also after the one repeat request. There is nothing for the user
    to correct: running the stage again asks the model again (PBH-85)."""


class PreflightFailed(HarnessError):
    """A check before the run found that it cannot work; nothing was paid.
    `check` names the check where its message does not."""

    def __init__(self, message: str, *, check: str | None = None) -> None:
        super().__init__(message)
        self.check = check


class BudgetExceeded(HarnessError):
    """Raised pre-emptively when the next call would breach the run budget."""

    def __init__(self, message: str, *, cost_usd: float = 0.0) -> None:
        super().__init__(message)
        # what the call that exceeded the budget cost; it is already counted
        self.cost_usd = cost_usd


class GateRejected(HarnessError):
    """Raised when a human gate rejects an artifact; carries feedback."""


class SandboxError(HarnessError):
    """Raised on a sandbox confinement or execution failure."""


class SandboxSetupError(SandboxError):
    """Raised when the container cannot run a command at all (Docker is not
    running, the image or the command is missing). This says nothing about the
    code under test, so it stops the run instead of counting as a failed check
    (PBH-40)."""


class AdapterError(HarnessError):
    """Raised when a provider/agent adapter call fails."""


class AgentCallFailed(AdapterError):
    """An implementer, reviewer or survey call failed (bad credentials, a
    server error, a timeout): there is no answer to judge, so the run stops
    without using a review round (PBH-42). Carries what the call still cost."""

    def __init__(
        self, message: str, *, input_tokens: int = 0, output_tokens: int = 0, cost_usd: float = 0.0
    ) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd
        # the HTTP status of the API error, when the CLI reported one
        self.api_status: int | None = None


class AnswerTruncated(AdapterError):
    """A text answer cut off at the output limit. It was paid for, so it
    carries what it cost (PBH-51)."""

    def __init__(
        self, message: str, *, input_tokens: int, output_tokens: int, cost_usd: float | None = None
    ) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd


class DagCycleError(HarnessError):
    """Raised when the ticket dependency graph contains a cycle."""


class DagReferenceError(HarnessError):
    """Raised when a ticket's Connections reference a ticket id that does
    not exist in the dependency graph (T-360)."""


class EpicClosureError(HarnessError):
    """Raised when a ticket depends on a ticket of another epic that its own
    epic does not declare a dependency on (the closure rule, T-640)."""


class PromptError(HarnessError):
    """Raised when a named prompt template is missing or rendering it is
    missing a required variable (T-090; see DECISIONS.md)."""


class EscalationRequired(HarnessError):
    """Raised when a run cannot proceed without human input — retry-budget
    exhaustion, unresolved ambiguity, or final-acceptance drift (T-530).
    Carries no attachment beyond its message; the caller is expected to
    have already recorded an `EscalationRecord` (harness.journal) before
    raising, and the orchestrator turns this into a clean halt rather than
    letting it surface as a traceback."""
