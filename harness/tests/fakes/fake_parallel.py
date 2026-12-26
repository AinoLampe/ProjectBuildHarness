"""Doubles for parallel-mode tests (PBH-8..PBH-10): a sandbox that never
touches docker but follows `for_root`, a thread-safe scripted coding agent and
a reviewer that fails chosen units."""

import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from harness.adapters.claude_code import ReviewResult
from harness.adapters.coding import AgentResult
from harness.budget import BudgetGuard
from harness.sandbox import CommandResult, Sandbox
from tests.fakes.fake_coding import agent_ok
from tests.fakes.fake_reviewer import review_result

_TICKET_RE = re.compile(r"T-\d{3}")


class RootSandbox(Sandbox):
    """Test commands never touch docker; `red` decides, per root, if the
    suite is red (used to simulate a regression on the merged tree)."""

    def __init__(self, root: Path, red: Callable[[Path], bool] | None = None) -> None:
        super().__init__(root=root)
        self._red = red

    def for_root(self, root: Path, *, read_only: Sequence[Path] = ()) -> "RootSandbox":
        return RootSandbox(root, self._red)

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        code = 1 if self._red is not None and self._red(self.root) else 0
        return CommandResult(exit_code=code, stdout="ok", stderr="")


def wait_until(condition: Callable[[], bool], what: str, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


class ParallelAgent:
    """Thread-safe fake coding agent. `files[(kind, ticket)]` is a list of
    file maps, one per call (the last one repeats).

    `after[ticket]` holds back that ticket's implement calls until it returns
    true: the way to order parallel units (PBH-71). `delay` only makes a unit
    slow and guarantees no order."""

    def __init__(
        self,
        files: dict[tuple[str, str], list[dict[str, str]]],
        delay: dict[str, float] | None = None,
        fail: dict[str, Exception] | None = None,
        cost: float = 0.0,
        guard: BudgetGuard | None = None,
        after: Mapping[str, Callable[[], bool]] | None = None,
    ) -> None:
        self.files = files
        self.delay = delay or {}
        self.fail = fail or {}
        self.cost = cost
        self.guard = guard
        self.after: Mapping[str, Callable[[], bool]] = after or {}
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.calls: list[tuple[str, str, Path, str]] = []
        self._counts: dict[tuple[str, str], int] = {}

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        ticket = _TICKET_RE.search(prompt)
        assert ticket is not None, prompt
        unit = ticket.group(0)
        kind = "resolve" if "resolving a git merge conflict" in prompt else "implement"
        with self.lock:
            attempt = self._counts.get((kind, unit), 0)
            self._counts[(kind, unit)] = attempt + 1
            self.calls.append((kind, unit, workdir, prompt))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if kind == "implement":
                time.sleep(self.delay.get(unit, 0.05))
                if unit in self.after:
                    wait_until(self.after[unit], f"the condition {unit} waits for")
            if unit in self.fail and kind == "implement":
                raise self.fail[unit]
            attempts = self.files.get((kind, unit), [{}])
            for rel, content in attempts[min(attempt, len(attempts) - 1)].items():
                target = sandbox.confine(workdir / rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            if self.guard is not None and kind == "implement":
                self.guard.record_direct_cost(unit, self.cost)
            return agent_ok(f"did {unit}")
        finally:
            with self.lock:
                self.active -= 1


class UnitReviewer:
    """Passes everything except the units in `failing`."""

    def __init__(self, failing: set[str] | None = None) -> None:
        self.failing = failing or set()

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        if ticket in self.failing:
            return review_result(passed=False, reasons=["not good enough"])
        return review_result(passed=True)
