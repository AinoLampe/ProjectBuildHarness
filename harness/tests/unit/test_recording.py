"""What the recording wrappers write (PBH-103)."""

from pathlib import Path

import pytest

from harness.adapters.coding import AgentResult
from harness.budget import BudgetGuard
from harness.core.clock import SystemClock
from harness.core.errors import AgentCallFailed, BudgetExceeded
from harness.folder import ProjectFolder
from harness.journal import read_run_log
from harness.recording import RecordingInspector


class _Failing:
    def inspect(self, prompt: str) -> AgentResult:
        raise AgentCallFailed("no answer", input_tokens=3, output_tokens=4, cost_usd=2.0)


def test_a_failed_call_is_logged_and_counted_under_its_own_name(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    inspector = RecordingInspector(
        _Failing(),
        "m",
        folder,
        SystemClock(),
        BudgetGuard(max_usd_per_run=1.0, warn_at_usd=1.0),
        effort="high",
    )

    with pytest.raises(BudgetExceeded, match=r"from survey\.failed_call"):
        inspector.inspect("prompt")

    [entry] = read_run_log(folder)
    assert (entry.stage, entry.provider_or_agent, entry.model) == ("survey", "claude-code", "m")
    assert (entry.prompt_template, entry.prompt_version) == ("failed_call", "-")
    assert (entry.input_tokens, entry.output_tokens, entry.estimated_cost_usd) == (3, 4, 2.0)
    assert (entry.effort, entry.event) == ("high", None)
