"""PBH-51: the call that exceeds the budget is counted, and no call follows."""

import threading
from dataclasses import replace
from pathlib import Path

import pytest

from harness.adapters.claude_code import ReviewResult
from harness.adapters.coding import AgentResult
from harness.adapters.text import GenerationResult, TokenUsage
from harness.budget import BudgetGuard
from harness.core.clock import FrozenClock
from harness.core.errors import AnswerTruncated, BudgetExceeded
from harness.folder import ProjectFolder
from harness.journal import read_progress, read_run_log
from harness.orchestrator import (
    _RecordingCodingAdapter,  # pyright: ignore[reportPrivateUsage]
    _RecordingInspector,  # pyright: ignore[reportPrivateUsage]
    _RecordingReviewerAdapter,  # pyright: ignore[reportPrivateUsage]
    _RecordingTextAdapter,  # pyright: ignore[reportPrivateUsage]
)
from harness.sandbox import Sandbox
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.projects import make_project
from tests.fakes.scripts import FIXED
from tests.fakes.scripts import FIXED as FIXED_CLOCK
from tests.fakes.stages import make_parallel_stage as make_stage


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
    args = {"model": "m", "folder": folder, "clock": FIXED_CLOCK, "guard": guard}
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
        clock=FIXED_CLOCK,
        max_output_tokens=1,
    )

    with pytest.raises(BudgetExceeded):
        adapter.generate("p", {}, template_name="t", template_version="1")

    (entry,) = read_run_log(folder)
    assert (entry.input_tokens, entry.estimated_cost_usd) == (1_000_000, 5.0)


class _CostlyImplementer(ParallelAgent):
    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        return replace(super().run(workdir, prompt, sandbox), cost_usd=7.0)


def test_a_parallel_session_starts_no_call_after_another_exceeded_the_budget(
    tmp_path: Path,
) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    guard = _guard()
    guard.record_direct_cost("earlier", 4.0)
    # both calls are running when T-010's exceeds the budget; T-020 returns after
    agent = ParallelAgent({}, after={"T-020": lambda: guard.total_spent_usd >= 11.0})
    costly = _CostlyImplementer({}, after={"T-010": lambda: agent.active >= 1})
    reviews: list[str] = []

    class Reviewer(UnitReviewer):
        def review(self, ticket: str, *args: object) -> ReviewResult:  # type: ignore[override]
            reviews.append(ticket)
            return super().review(ticket, *args)  # type: ignore[arg-type]

    class Implementer:
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            chosen = costly if "T-010" in prompt else agent
            return chosen.run(workdir, prompt, sandbox)

    args = {"model": "m", "folder": folder, "clock": FrozenClock(FIXED), "guard": guard}
    stage = make_stage(
        folder,
        version,
        budget=guard,
        reviewer=_RecordingReviewerAdapter(inner=Reviewer(), **args),  # type: ignore
    )

    with pytest.raises(BudgetExceeded):
        stage.run(folder, _RecordingCodingAdapter(inner=Implementer(), **args), rendered_prompt="")  # type: ignore

    assert "T-020" not in reviews and "T-010" not in reviews
    assert guard.total_spent_usd == 11.0


def test_a_budget_stop_while_merging_keeps_the_other_finished_units(tmp_path: Path) -> None:
    stopped = threading.Event()

    class NoResolver(ParallelAgent):
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            if "resolving a git merge conflict" in prompt:
                stopped.set()
                raise BudgetExceeded("spent")
            return super().run(workdir, prompt, sandbox)

    folder, version = make_project(tmp_path, {10: [], 20: [], 30: []})
    agent = NoResolver(
        {
            ("implement", "T-010"): [{"src/shared.py": "ten\n"}],
            ("implement", "T-020"): [{"src/shared.py": "twenty\n"}],
            ("implement", "T-030"): [{"src/other.py": "thirty\n"}],
        },
        # merge order: T-010, then T-020 (stops the budget), then T-030
        after={
            "T-020": lambda: (folder.root / "src" / "shared.py").exists(),
            "T-030": stopped.is_set,
        },
    )

    with pytest.raises(BudgetExceeded, match="T-020"):
        make_stage(folder, version, max_sessions=3).run(folder, agent, rendered_prompt="")

    assert sorted(entry.ticket for entry in read_progress(folder)) == ["T-010", "T-030"]


def test_a_cut_off_text_answer_is_logged_and_counted(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    cut = AnswerTruncated("cut", input_tokens=10, output_tokens=1_000, cost_usd=None)
    guard = _guard()
    adapter = _RecordingTextAdapter(
        inner=FakeTextAdapter([cut]),
        guard=guard,
        model="claude-opus-4-8",
        stage="concept",
        folder=folder,
        clock=FIXED_CLOCK,
        max_output_tokens=1_000,
    )

    with pytest.raises(AnswerTruncated):
        adapter.generate("p", {})

    (entry,) = read_run_log(folder)
    assert entry.output_tokens == 1_000
    assert entry.estimated_cost_usd > 0
    assert guard.total_spent_usd == pytest.approx(entry.estimated_cost_usd)
