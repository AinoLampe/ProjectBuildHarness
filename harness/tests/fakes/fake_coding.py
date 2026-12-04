"""Reference `CodingAgentAdapter` double: simulates writing `src/` (and
journal) files from a script, no real agent or spend (guidelines §4.3)."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.adapters.coding import AgentResult
from harness.adapters.text import TokenUsage
from harness.core.errors import AdapterError
from harness.sandbox import Sandbox


def report_json(
    summary: str = "implemented",
    *,
    responses: list[tuple[str, str, str]] | None = None,
    open_questions: list[str] | None = None,
    decisions: list[tuple[str, str, str]] | None = None,
    deviations: list[str] | None = None,
) -> str:
    """The `ResolutionReport` JSON an implementer ends its turn with (T-660)."""
    return json.dumps(
        {
            "summary": summary,
            "changed_files": [],
            "deviations": deviations or [],
            "decisions": [
                {"conflict": c, "resolution": r, "reasoning": w} for c, r, w in decisions or []
            ],
            "finding_responses": [
                {"finding_id": i, "action": a, "explanation": e} for i, a, e in responses or []
            ],
            "open_questions": open_questions or [],
        }
    )


def agent_ok(summary: str = "implemented", *, cost_usd: float = 0.0, **kwargs: Any) -> AgentResult:
    return AgentResult(
        success=True,
        summary=report_json(summary, **kwargs),
        usage=TokenUsage(1, 1),
        cost_usd=cost_usd,
    )


@dataclass(frozen=True)
class ScriptedRun:
    """One scripted `run()` outcome: files to write (relative-path ->
    content) plus the `AgentResult` to return."""

    result: AgentResult
    writes: dict[str, str] = field(default_factory=dict[str, str])


class FakeCodingAgent:
    """Returns each scripted `ScriptedRun` in order, writing its `writes`
    relative to `workdir` first; a scripted `Exception` is raised wrapped as
    `AdapterError`. Records every call (workdir, prompt) for assertions."""

    def __init__(self, script: list[ScriptedRun | Exception]) -> None:
        self._script = list(script)
        self._index = 0
        self.calls: list[tuple[Path, str]] = []

    def queue(self, *items: ScriptedRun | Exception) -> None:
        """Add scripted runs after the pending ones."""
        self._script.extend(items)

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        self.calls.append((workdir, prompt))
        if self._index >= len(self._script):
            raise AdapterError("FakeCodingAgent script exhausted")

        next_item = self._script[self._index]
        self._index += 1

        if isinstance(next_item, Exception):
            raise AdapterError(str(next_item)) from next_item

        for relative_path, content in next_item.writes.items():
            target = sandbox.confine(workdir / relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        return next_item.result
