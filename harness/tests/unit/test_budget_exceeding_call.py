"""PBH-51: the call that exceeds the budget is counted, and no call follows."""

from pathlib import Path

import pytest

from harness.adapters.coding import AgentResult
from harness.adapters.text import GenerationResult, TokenUsage
from harness.budget import BudgetGuard
from harness.core.errors import BudgetExceeded
from harness.folder import ProjectFolder
from harness.journal import read_run_log
from harness.orchestrator import (
    _RecordingCodingAdapter,  # pyright: ignore[reportPrivateUsage]
    _RecordingInspector,  # pyright: ignore[reportPrivateUsage]
    _RecordingReviewerAdapter,  # pyright: ignore[reportPrivateUsage]
    _RecordingTextAdapter,  # pyright: ignore[reportPrivateUsage]
)
from harness.sandbox import Sandbox
from tests.fakes.fake_text import FakeTextAdapter
from tests.unit.test_orchestrator import FIXED


class _Agent:
    """Implementer, reviewer and inspector that cost $7 per call."""

    def __init__(self) -> None:
        self.calls = 0

    def _result(self) -> AgentResult:
        self.calls += 1
        return AgentResult(success=True, summary="ok", usage=TokenUsage(1, 1), cost_usd=7.0)

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        return self._result()

    def review(self, *_args: object) -> AgentResult:
        return self._result()

    def inspect(self, prompt: str) -> AgentResult:
        return self._result()


def _guard() -> BudgetGuard:
    return BudgetGuard(max_usd_per_run=10.0, warn_at_usd=100.0)


def test_the_exceeding_cost_is_added_and_nothing_more_may_start() -> None:
    guard = _guard()
    guard.record_direct_cost("a", 4.0)

    with pytest.raises(BudgetExceeded):
        guard.record_direct_cost("b", 50.0)

    assert guard.total_spent_usd == 54.0
    for start in (
        guard.ensure_not_exceeded,
        lambda: guard.reserve("s2", 0.0),
        lambda: guard.check_headroom("claude-haiku-4-5", est_input_tokens=1, max_output_tokens=1),
    ):
        with pytest.raises(BudgetExceeded):
            start()


@pytest.mark.parametrize("role", ["implement", "review", "inspect"])
def test_agent_calls_are_logged_and_counted_and_the_next_one_is_not_started(
    tmp_path: Path, role: str
) -> None:
    folder, guard, agent = ProjectFolder(tmp_path), _guard(), _Agent()
    args = {"model": "m", "folder": folder, "clock": FIXED, "guard": guard}
    implementer = _RecordingCodingAdapter(inner=agent, **args)  # type: ignore[arg-type]
    reviewer = _RecordingReviewerAdapter(inner=agent, **args)  # type: ignore[arg-type]
    inspector = _RecordingInspector(inner=agent, **args)  # type: ignore[arg-type]
    calls = {
        "implement": lambda: implementer.run(tmp_path, "p", Sandbox(root=tmp_path)),
        "review": lambda: reviewer.review("T-1", [], "c", "o", "p"),
        "inspect": lambda: inspector.inspect("p"),
    }
    guard.record_direct_cost("earlier", 4.0)

    with pytest.raises(BudgetExceeded):
        calls[role]()
    with pytest.raises(BudgetExceeded):
        calls[role]()  # e.g. another parallel session

    assert agent.calls == 1
    assert guard.total_spent_usd == 11.0
    assert [entry.estimated_cost_usd for entry in read_run_log(folder)] == [7.0]


def test_a_text_call_that_exceeds_the_budget_is_in_the_run_log(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    inner = FakeTextAdapter([GenerationResult("answer", TokenUsage(1_000_000, 0))])
    adapter = _RecordingTextAdapter(
        inner=inner,
        guard=BudgetGuard(max_usd_per_run=1.0, warn_at_usd=100.0),
        model="claude-opus-4-8",
        stage="concept",
        folder=folder,
        clock=FIXED,
        max_output_tokens=1,
    )

    with pytest.raises(BudgetExceeded):
        adapter.generate("p", {}, template_name="t", template_version="1")

    (entry,) = read_run_log(folder)
    assert (entry.input_tokens, entry.estimated_cost_usd) == (1_000_000, 15.0)
