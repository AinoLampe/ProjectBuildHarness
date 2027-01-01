"""An orchestrator double for the CLI tests (PBH-96)."""

from harness.orchestrator import OrchestratorResult


class StubOrchestrator:
    def __init__(self, result: OrchestratorResult) -> None:
        self._result = result
        self.invalidated_from: str | None = None

    def run(self) -> OrchestratorResult:
        return self._result

    def invalidate_from(self, stage: str) -> None:
        self.invalidated_from = stage
