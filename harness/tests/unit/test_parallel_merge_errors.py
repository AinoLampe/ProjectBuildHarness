"""PBH-57: an error while merging does not throw away finished work."""

from pathlib import Path

import pytest

from harness.adapters.claude_cli import UsageLimitReached
from harness.core.errors import AdapterError, BudgetExceeded
from harness.journal import read_sessions
from harness.stages.parallel import Integrator, _Attempt  # pyright: ignore[reportPrivateUsage]
from harness.workspace import Session
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.git_state import merged_files, progress_tickets
from tests.fakes.projects import make_project
from tests.fakes.stages import make_parallel_stage as make_stage

_ERRORS: list[Exception] = [
    AdapterError("the check timed out"),
    UsageLimitReached("limit", kind="usage"),
    BudgetExceeded("no budget left"),
]


@pytest.mark.parametrize("error", _ERRORS, ids=["timeout", "usage-limit", "budget"])
def test_finished_work_survives_an_error_while_merging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: [], 30: [10]})
    original = Integrator._attempt  # pyright: ignore[reportPrivateUsage]
    failures: list[Exception] = [error]

    def attempt(self: Integrator, session: Session, *args: object, **kwargs: bool) -> object:
        if session.unit_id == "T-010" and failures:
            raise failures.pop()
        return original(self, session, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Integrator, "_attempt", attempt)
    agent = ParallelAgent(
        {
            ("implement", "T-010"): [{"src/a.py": "A\n"}],
            ("implement", "T-020"): [{"src/b.py": "B\n"}],
            ("implement", "T-030"): [{"src/c.py": "C\n"}],
        }
    )
    with pytest.raises(type(error)):
        make_stage(folder, version).run(folder, agent, rendered_prompt="")

    assert progress_tickets(folder) == ["T-020"] and "src/b.py" in merged_files(folder)
    assert {s.state for s in read_sessions(folder)} == {"failed", "merged"}
    assert "T-030" not in {call[1] for call in agent.calls}

    again = ParallelAgent({("implement", "T-030"): [{"src/c.py": "C\n"}]})
    make_stage(folder, version).run(folder, again, rendered_prompt="")

    assert {call[1] for call in again.calls} == {"T-030"}  # not implemented a second time
    assert {"src/a.py", "src/b.py", "src/c.py"} <= merged_files(folder)
    assert {"T-010", "T-020", "T-030"} <= set(progress_tickets(folder))
    assert not list(folder.journal_dir.rglob("pending-merge.json"))


def test_an_error_while_reimplementing_keeps_the_first_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = make_project(tmp_path, {10: []})
    original = Integrator._attempt  # pyright: ignore[reportPrivateUsage]
    conflicted: list[str] = []

    def attempt(self: Integrator, session: Session, *args: object, **kwargs: bool) -> object:
        if not conflicted:
            conflicted.append(session.unit_id)
            return _Attempt(None, ["src/a.py"], "conflict in src/a.py")
        return original(self, session, *args, **kwargs)  # type: ignore[arg-type]

    def reimplement(self: Integrator, *_: object) -> object:
        self.ws.create_session("T-010")  # recreates the unit branch, empty
        raise AdapterError("boom")

    monkeypatch.setattr(Integrator, "_attempt", attempt)
    monkeypatch.setattr(Integrator, "_reimplement", reimplement)
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})
    with pytest.raises(AdapterError):
        make_stage(folder, version).run(folder, agent, rendered_prompt="")

    again = ParallelAgent({})
    make_stage(folder, version).run(folder, again, rendered_prompt="")

    assert not again.calls and "src/a.py" in merged_files(folder)
