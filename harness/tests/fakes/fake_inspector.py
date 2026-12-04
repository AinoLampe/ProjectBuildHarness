"""Reference `InspectorAdapter` double (T-610): scripted read-only agent
results, no process, no spend."""

from harness.adapters.coding import AgentResult
from harness.adapters.text import TokenUsage
from harness.core.errors import AdapterError

SUMMARY_JSON = (
    '{"architecture": "Layered Python service", "main_components": "api, store", '
    '"conventions": "ruff + pyright strict", "entry_points": "python -m app", '
    '"test_build_commands": "pytest", "risks": "none"}'
)


def inspect_result(text: str = SUMMARY_JSON, *, cost_usd: float = 0.0) -> AgentResult:
    return AgentResult(success=True, summary=text, usage=TokenUsage(1, 1), cost_usd=cost_usd)


class FakeInspector:
    def __init__(self, script: list[AgentResult] | None = None) -> None:
        self._script = list(script) if script is not None else []
        self._index = 0
        self.prompts: list[str] = []

    def inspect(self, prompt: str) -> AgentResult:
        self.prompts.append(prompt)
        if self._index >= len(self._script):
            raise AdapterError("FakeInspector script exhausted")
        item = self._script[self._index]
        self._index += 1
        return item
