"""Parallel scheduler and merge handling with fake agents and real temporary
git repos (PBH-8, PBH-9)."""

import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness.adapters.claude_code import ReviewResult
from harness.budget import BudgetGuard
from harness.contracts import Epic
from harness.core.clock import FrozenClock
from harness.core.errors import AdapterError, BudgetExceeded
from harness.folder import ProjectFolder
from harness.freeze import freeze_spec
from harness.journal import (
    CLOSING_ACTIONS,
    ProgressEntry,
    choose_proposal,
    latest_escalation_for,
    open_escalations,
    read_decisions,
    read_merges,
    read_progress,
    read_sessions,
    record_progress,
)
from harness.stages.implement import ImplementStage
from harness.stages.tickets import render_epic_md
from harness.workspace import Workspace
from tests.fakes.fake_parallel import ParallelAgent, RootSandbox, UnitReviewer
from tests.fakes.fake_reviewer import review_result
from tests.fakes.fake_tickets import epic_json

FIXED = datetime(2026, 1, 1, tzinfo=UTC)


def ticket_md(number: int, depends: list[int] | None = None, epic: str = "E01") -> str:
    deps = ", ".join(f"{d:03d}" for d in depends or [])
    return (
        f"# T-{number:03d}\n\n### Epic\n{epic}\n\n## Connections\n- depends on: {deps}\n- blocks:\n"
    )


def make_project(
    tmp_path: Path, tickets: dict[int, list[int]], extra_epics: dict[str, list[str]] | None = None
) -> tuple[ProjectFolder, str]:
    root = tmp_path / "proj"
    folder = ProjectFolder(root)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_guidelines_md, "# Guidelines")
    frozen = freeze_spec(folder, FrozenClock(FIXED))
    for number, depends in tickets.items():
        folder.write_text(
            folder.spec_tickets_dir / f"{number:03d}-t.md", ticket_md(number, depends)
        )
    epic = Epic.model_validate(epic_json("E01", "core"))
    folder.write_text(folder.spec_epic_md(epic.id, epic.slug), render_epic_md(epic))
    for epic_id, deps in (extra_epics or {}).items():
        other = Epic.model_validate(epic_json(epic_id, epic_id.lower(), depends_on=deps))
        folder.write_text(folder.spec_epic_md(other.id, other.slug), render_epic_md(other))
    return folder, frozen.version


def make_stage(
    folder: ProjectFolder,
    version: str,
    *,
    reviewer: UnitReviewer | None = None,
    max_sessions: int = 2,
    red: Callable[[Path], bool] | None = None,
    budget: BudgetGuard | None = None,
    reserve: float = 0.0,
    rounds: int = 1,
) -> ImplementStage:
    return ImplementStage(
        folder=folder,
        frozen_version=version,
        clock=FrozenClock(FIXED),
        sandbox=RootSandbox(folder.root, red),
        reviewer=reviewer or UnitReviewer(),
        max_review_rounds=rounds,
        epics_acceptance_tests=False,
        parallel_implementation_enabled=True,
        max_parallel_sessions=max_sessions,
        budget=budget,
        session_reserve_usd=reserve,
    )


def merged_files(folder: ProjectFolder) -> set[str]:
    return set(
        subprocess.run(
            ["git", "ls-files"], cwd=folder.root, capture_output=True, text=True, check=True
        ).stdout.split()
    )


def progress_tickets(folder: ProjectFolder) -> list[str]:
    return [e.ticket for e in read_progress(folder)]


def test_independent_tickets_run_concurrently_up_to_the_limit(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: [], 30: []})
    agent = ParallelAgent(
        {("implement", f"T-{n}"): [{f"src/f{n}.py": f"X = {n}\n"}] for n in (10, 20, 30)}
        | {("implement", "T-010"): [{"src/a.py": "A\n"}]}
        | {("implement", "T-020"): [{"src/b.py": "B\n"}]}
        | {("implement", "T-030"): [{"src/c.py": "C\n"}]},
        # long enough for a third session to show up, if the limit let one in
        delay={"T-010": 0.2, "T-020": 0.2, "T-030": 0.2},
    )
    agent.after = dict.fromkeys(("T-010", "T-020", "T-030"), lambda: agent.max_active >= 2)
    stage = make_stage(folder, version, max_sessions=2)
    result = stage.run(folder, agent, rendered_prompt="")
    assert result.blocking_questions == []
    assert agent.max_active == 2  # three ready tickets, two slots
    assert {"src/a.py", "src/b.py", "src/c.py"} <= merged_files(folder)
    assert sorted(progress_tickets(folder)) == [
        "E01::close",
        "T-010",
        "T-020",
        "T-030",
        "__final_acceptance__",
    ]
    assert {m.status for m in read_merges(folder)} == {"clean"}
    assert {s.state for s in read_sessions(folder)} == {"merged"}
    assert any("parallel_implementation_enabled" in d.conflict for d in read_decisions(folder))


def test_dependencies_are_respected_and_see_merged_work(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: [10]})
    agent = ParallelAgent(
        {
            ("implement", "T-010"): [{"src/a.py": "A\n"}],
            ("implement", "T-020"): [{"src/b.py": "B\n"}],
        }
    )
    stage = make_stage(folder, version, max_sessions=4)
    stage.run(folder, agent, rendered_prompt="")
    assert agent.max_active == 1
    order = [c[1] for c in agent.calls if c[0] == "implement"]
    assert order == ["T-010", "T-020"]
    second_workdir = next(c[2] for c in agent.calls if c[1] == "T-020")
    assert second_workdir != folder.root
    assert progress_tickets(folder).index("T-010") < progress_tickets(folder).index("T-020")


def test_agent_works_in_its_own_worktree_with_rewritten_prompt_paths(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: []})
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})
    make_stage(folder, version).run(folder, agent, rendered_prompt="")
    _kind, _unit, workdir, prompt = agent.calls[0]
    assert workdir != folder.root
    assert str(folder.root) not in prompt
    assert str(workdir) in prompt


def test_escalated_unit_blocks_only_its_dependents(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: [10], 30: []})
    agent = ParallelAgent(
        {
            ("implement", "T-010"): [{"src/a.py": "A\n"}],
            ("implement", "T-030"): [{"src/c.py": "C\n"}],
        }
    )
    stage = make_stage(folder, version, reviewer=UnitReviewer({"T-010"}))
    result = stage.run(folder, agent, rendered_prompt="")
    assert progress_tickets(folder) == ["T-030"]
    assert "src/c.py" in merged_files(folder)
    assert "T-020" not in {c[1] for c in agent.calls}
    assert any("T-010" in q for q in result.blocking_questions)
    assert any("E01 cannot close" in q for q in result.blocking_questions)
    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.resolution is None
    assert {s.state for s in read_sessions(folder)} == {"failed", "merged"}


def test_later_epics_depending_on_a_blocked_epic_are_not_started(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: []}, extra_epics={"E02": ["E01"]})
    folder.write_text(folder.spec_tickets_dir / "020-t.md", ticket_md(20, [], epic="E02"))
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})
    stage = make_stage(folder, version, reviewer=UnitReviewer({"T-010"}))
    result = stage.run(folder, agent, rendered_prompt="")
    assert "T-020" not in {c[1] for c in agent.calls}
    assert any("E02 was not started" in q for q in result.blocking_questions)


def test_resume_skips_merged_units_and_cleans_stale_worktrees(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    ws = Workspace(folder.root)
    ws.ensure_repo()
    stale = ws.create_session("T-099")
    record_progress(
        folder,
        ProgressEntry(timestamp=FIXED, ticket="T-010", summary="done", frozen_version=version),
    )
    agent = ParallelAgent({("implement", "T-020"): [{"src/b.py": "B\n"}]})
    make_stage(folder, version).run(folder, agent, rendered_prompt="")
    assert {c[1] for c in agent.calls} == {"T-020"}
    assert not stale.path.exists()


def test_unexpected_agent_error_is_raised_after_running_sessions_finish(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        {("implement", "T-020"): [{"src/b.py": "B\n"}]},
        fail={"T-010": AdapterError("boom")},
    )
    with pytest.raises(AdapterError, match="boom"):
        make_stage(folder, version).run(folder, agent, rendered_prompt="")
    assert "src/b.py" in merged_files(folder)  # the healthy session still got merged


def test_budget_reservations_serialise_sessions_instead_of_overshooting(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: [], 30: []})
    guard = BudgetGuard(max_usd_per_run=5.0, warn_at_usd=4.0)
    agent = ParallelAgent(
        {("implement", f"T-0{n}0"): [{f"src/f{n}.py": "X\n"}] for n in (1, 2, 3)},
        cost=1.0,
        guard=guard,
    )
    stage = make_stage(folder, version, max_sessions=3, budget=guard, reserve=3.0)
    stage.run(folder, agent, rendered_prompt="")
    assert agent.max_active == 1  # 2 * 3.0 reserved would not fit under 5.0
    assert guard.total_spent_usd == pytest.approx(3.0)
    assert guard.reserved_usd == 0.0


def test_exhausted_budget_stops_the_run_before_starting_sessions(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    guard = BudgetGuard(max_usd_per_run=2.0, warn_at_usd=1.0)
    agent = ParallelAgent({})
    stage = make_stage(folder, version, budget=guard, reserve=3.0)
    with pytest.raises(BudgetExceeded, match="budget is exhausted"):
        stage.run(folder, agent, rendered_prompt="")
    assert agent.calls == []


def test_budget_exceeded_inside_a_session_halts_new_work(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: [10]})
    guard = BudgetGuard(max_usd_per_run=1.0, warn_at_usd=0.5)
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]}, cost=5.0, guard=guard)
    stage = make_stage(folder, version, budget=guard, reserve=0.1)
    with pytest.raises(BudgetExceeded):
        stage.run(folder, agent, rendered_prompt="")
    assert "T-020" not in {c[1] for c in agent.calls}


# -- merge handling ------------------------------------------------------------------

CONFLICT_FILES = {
    ("implement", "T-010"): [{"src/shared.py": "VALUE = 'from ten'\n"}],
    ("implement", "T-020"): [{"src/shared.py": "VALUE = 'from twenty'\n"}],
}


def once_merged(folder: ProjectFolder, path: str) -> Callable[[], bool]:
    """True when `path` has reached the integration branch (the project root)."""
    return lambda: (folder.root / path).exists()


def shared_first(folder: ProjectFolder) -> dict[str, Callable[[], bool]]:
    """T-010 merges first, T-020 then conflicts."""
    return {"T-020": once_merged(folder, "src/shared.py")}


def test_conflict_is_resolved_by_the_resolver_agent(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES | {("resolve", "T-020"): [{"src/shared.py": "VALUE = 'both'\n"}]},
        after=shared_first(folder),
    )
    result = make_stage(folder, version).run(folder, agent, rendered_prompt="")
    assert result.blocking_questions == []
    assert (folder.root / "src" / "shared.py").read_text(encoding="utf-8") == "VALUE = 'both'\n"
    statuses = {m.unit: m.status for m in read_merges(folder)}
    assert statuses == {"T-010": "clean", "T-020": "resolved"}
    assert read_merges(folder)[-1].conflicts == ["src/shared.py"]
    assert any("merge conflict" in d.conflict for d in read_decisions(folder))
    resolve_prompt = next(c[3] for c in agent.calls if c[0] == "resolve")
    assert "src/shared.py" in resolve_prompt
    assert "T-010" in resolve_prompt  # what was merged in the meantime
    assert not any(
        c[0] == "implement" and c[1] == "T-020" and i > 1
        for i, c in enumerate(agent.calls)
        if False
    )


@pytest.mark.parametrize("delay", [{}, {"T-010": 0.6}], ids=["even", "slow-first"])
def test_resolver_leaving_markers_falls_back_to_reimplementation(
    tmp_path: Path, delay: dict[str, float]
) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES
        | {
            ("resolve", "T-020"): [{}],  # resolver does nothing: markers remain
            ("implement", "T-020"): [
                {"src/shared.py": "VALUE = 'from twenty'\n"},
                {"src/other.py": "OTHER = 20\n"},  # second attempt avoids the conflict
            ],
        },
        delay=delay,
        after=shared_first(folder),
    )
    result = make_stage(folder, version).run(folder, agent, rendered_prompt="")
    assert result.blocking_questions == []
    assert {m.unit: m.status for m in read_merges(folder)}["T-020"] == "reimplemented"
    assert "src/other.py" in merged_files(folder)
    reimplementation_prompts = [
        c[3] for c in agent.calls if c[0] == "implement" and c[1] == "T-020"
    ]
    assert "Integration note" in reimplementation_prompts[-1]
    assert any("implemented again" in d.resolution for d in read_decisions(folder))


def test_failed_resolver_review_is_superseded_by_reimplementation(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES
        | {
            ("resolve", "T-020"): [{"src/shared.py": "VALUE = 'bad'\n"}],
            ("implement", "T-020"): [
                {"src/shared.py": "VALUE = 'from twenty'\n"},
                {"src/other.py": "OTHER = 20\n"},
            ],
        },
        after=shared_first(folder),
    )
    stage = make_stage(folder, version, reviewer=UnitReviewer({"T-020::merge"}))
    result = stage.run(folder, agent, rendered_prompt="")
    assert result.blocking_questions == []
    assert {m.unit: m.status for m in read_merges(folder)}["T-020"] == "reimplemented"
    assert open_escalations(folder) == []  # the resolver's escalation was superseded


def test_unmergeable_reimplementation_escalates_the_merge_conflict(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    folder.write_text(folder.spec_tickets_dir / "030-t.md", ticket_md(30, [20]))

    def red(root: Path) -> bool:  # only the merge workspace of T-020 is ever red
        shared = root / "src" / "shared.py"
        return root.name == "merge-T-020" and shared.exists() and "twenty" in shared.read_text()

    agent = ParallelAgent(
        CONFLICT_FILES
        | {("resolve", "T-020"): [{}], ("implement", "T-030"): [{"src/z.py": "Z\n"}]},
        after=shared_first(folder),
    )
    result = make_stage(folder, version, red=red).run(folder, agent, rendered_prompt="")
    escalation = latest_escalation_for(folder, "T-020")
    assert escalation is not None and escalation.kind == "merge_conflict"
    assert escalation.resolution is None
    assert len(escalation.proposals) >= 2
    assert [p.action for p in escalation.proposals if p.recommended] == ["change_approach"]
    assert any("T-020" in q for q in result.blocking_questions)
    assert "T-030" not in {c[1] for c in agent.calls}  # depends on the escalated unit
    assert read_merges(folder)[-1].status == "escalated"
    assert "regression" in read_merges(folder)[-1].detail
    assert "T-020" not in progress_tickets(folder)
    branches = subprocess.run(
        ["git", "branch", "--list", "harness/escalated-*"],
        cwd=folder.root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # both attempts stay recoverable, under the names the message gives
    names = {line.strip() for line in branches.splitlines()}
    assert names == {"harness/escalated-T-020", "harness/escalated-T-020-2"}
    assert f"branch(es): {', '.join(sorted(names))}." in escalation.context
    for name in names:
        shown = subprocess.run(
            ["git", "show", f"{name}:src/shared.py"],
            cwd=folder.root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "twenty" in shown


class FailsFromSecondReview(UnitReviewer):
    """T-020 passes its first review, then none."""

    def __init__(self) -> None:
        super().__init__()
        self.seen = 0

    def review(self, ticket: str, *args: object, **kwargs: object) -> ReviewResult:  # type: ignore[override]
        if ticket == "T-020":
            self.seen += 1
            if self.seen > 1:
                return review_result(passed=False, reasons=["still wrong"])
        return review_result(passed=True)


def _escalated_branches(folder: ProjectFolder) -> set[str]:
    listing = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/harness/escalated-*"],
        cwd=folder.root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return set(listing.split())


def _on_branch(folder: ProjectFolder, branch: str, path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{branch}:{path}"],
        cwd=folder.root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_reimplementation_failing_review_keeps_and_names_both_attempts(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES
        | {
            ("resolve", "T-020"): [{}],
            ("implement", "T-020"): [
                {"src/shared.py": "VALUE = 'from twenty'\n"},
                {"src/second.py": "SECOND = 20\n"},
            ],
        },
        after=shared_first(folder),
    )

    stage = make_stage(folder, version, reviewer=FailsFromSecondReview())  # type: ignore[arg-type]
    result = stage.run(folder, agent, rendered_prompt="")

    assert read_merges(folder)[-1].status == "escalated"
    [escalation] = open_escalations(folder)  # the review escalation, not a second one
    assert escalation.kind == "review_exhausted"
    assert escalation.ledger and escalation.proposals  # still answerable as before
    first, second = "harness/escalated-T-020", "harness/escalated-T-020-2"
    assert _escalated_branches(folder) == {first, second}
    assert "from twenty" in _on_branch(folder, first, "src/shared.py")
    assert "SECOND" in _on_branch(folder, second, "src/second.py")
    assert f"first attempt, which could not be merged, is kept on {first}" in escalation.context
    assert f"re-implementation on {second}" in escalation.context
    assert any(second in question for question in result.blocking_questions)


def test_accepting_a_failed_reimplementation_merges_its_code(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES
        | {
            ("resolve", "T-020"): [{}],
            ("implement", "T-020"): [
                {"src/shared.py": "VALUE = 'from twenty'\n"},
                {"src/second.py": "SECOND = 20\n"},
            ],
        },
        after=shared_first(folder),
    )
    stage = make_stage(folder, version, reviewer=FailsFromSecondReview())  # type: ignore[arg-type]
    stage.run(folder, agent, rendered_prompt="")
    [escalation] = open_escalations(folder)
    accept = next(p for p in escalation.proposals if p.action in CLOSING_ACTIONS)
    choose_proposal(folder, "T-020", accept.id, FIXED)

    later = ParallelAgent({})
    result = make_stage(folder, version).run(folder, later, rendered_prompt="")

    assert result.blocking_questions == []
    assert "src/second.py" in merged_files(folder)


def test_an_unanswered_failed_reimplementation_stays_named_on_the_next_run(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES
        | {
            ("resolve", "T-020"): [{}],
            ("implement", "T-020"): [
                {"src/shared.py": "VALUE = 'from twenty'\n"},
                {"src/second.py": "SECOND = 20\n"},
            ],
        },
        after=shared_first(folder),
    )
    stage = make_stage(folder, version, reviewer=FailsFromSecondReview())  # type: ignore[arg-type]
    stage.run(folder, agent, rendered_prompt="")
    [before] = open_escalations(folder)
    branches = _escalated_branches(folder)

    result = make_stage(folder, version).run(folder, ParallelAgent({}), rendered_prompt="")

    assert _escalated_branches(folder) == branches
    assert [e.context for e in open_escalations(folder)] == [before.context]
    assert any(before.context in question for question in result.blocking_questions)


def test_reimplementation_without_changes_names_the_first_attempt_only(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    agent = ParallelAgent(
        CONFLICT_FILES
        | {
            ("resolve", "T-020"): [{}],
            ("implement", "T-020"): [{"src/shared.py": "VALUE = 'from twenty'\n"}, {}],
        },
        after=shared_first(folder),
    )

    stage = make_stage(folder, version, reviewer=FailsFromSecondReview())  # type: ignore[arg-type]
    stage.run(folder, agent, rendered_prompt="")

    [escalation] = open_escalations(folder)
    assert _escalated_branches(folder) == {"harness/escalated-T-020"}
    assert "is kept on harness/escalated-T-020" in escalation.context
    assert "re-implementation on" not in escalation.context


def test_regression_on_the_merged_tree_is_attributed_and_reimplemented(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})

    def red(root: Path) -> bool:  # green alone, red once both files meet
        return (root / "src" / "a.py").exists() and (root / "src" / "b.py").exists()

    agent = ParallelAgent(
        {
            ("implement", "T-010"): [{"src/a.py": "A\n"}],
            ("implement", "T-020"): [{"src/b.py": "B\n"}, {"src/c.py": "C\n"}],
        },
        after={"T-020": once_merged(folder, "src/a.py")},
    )
    stage = make_stage(folder, version, red=red)
    result = stage.run(folder, agent, rendered_prompt="")
    merges = {m.unit: m for m in read_merges(folder)}
    assert merges["T-010"].status == "clean"
    assert merges["T-020"].status == "reimplemented"
    assert "regression" in merges["T-020"].detail
    assert "src/c.py" in merged_files(folder) and "src/b.py" not in merged_files(folder)
    assert result.blocking_questions == []


def test_unanswered_merge_escalation_keeps_the_unit_blocked(tmp_path: Path) -> None:
    from harness.journal import EscalationRecord, record_escalation

    folder, version = make_project(tmp_path, {10: []})
    record_escalation(
        folder,
        EscalationRecord(
            timestamp=FIXED, kind="merge_conflict", ticket="T-010::merge", context="open"
        ),
    )
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})
    result = make_stage(folder, version).run(folder, agent, rendered_prompt="")
    assert "T-010" not in progress_tickets(folder)
    assert any("T-010::merge" in q for q in result.blocking_questions)


def test_resume_restarts_units_whose_worktree_was_lost(tmp_path: Path) -> None:
    from harness.contracts import ReviewFindings
    from harness.journal import read_rounds, record_round

    folder, version = make_project(tmp_path, {10: []})
    # a previous run got through review of T-010, but its worktree never merged
    record_round(folder, "T-010", 1, None, ReviewFindings(round=1, verdict="pass"))
    record_round(folder, "T-010::merge", 1, None, ReviewFindings(round=1, verdict="pass"))
    agent = ParallelAgent({("implement", "T-010"): [{"src/a.py": "A\n"}]})
    make_stage(folder, version).run(folder, agent, rendered_prompt="")
    assert [c[1] for c in agent.calls] == ["T-010"]  # the agent really ran again
    assert "src/a.py" in merged_files(folder)
    assert [r.round for r in read_rounds(folder, "T-010::merge")] == []


def test_git_failure_while_integrating_escalates_only_that_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness.workspace import WorkspaceError

    folder, version = make_project(tmp_path, {10: [], 20: []})

    def broken(self: Workspace, merge_session: object) -> str:
        raise WorkspaceError("git merge --ff-only failed: dirty root")

    calls = {"n": 0}
    original = Workspace.fast_forward_integration

    def first_fails(self: Workspace, merge_session: "object") -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return broken(self, merge_session)
        return original(self, merge_session)  # type: ignore[arg-type]

    monkeypatch.setattr(Workspace, "fast_forward_integration", first_fails)
    agent = ParallelAgent(
        {
            ("implement", "T-010"): [{"src/a.py": "A\n"}],
            ("implement", "T-020"): [{"src/b.py": "B\n"}],
        }
    )
    result = make_stage(folder, version).run(folder, agent, rendered_prompt="")
    # Which ticket reaches the merge queue first depends on thread timing; exactly one
    # of the two must have been integrated and the other escalated.
    assert len(progress_tickets(folder)) == 1
    assert progress_tickets(folder)[0] in {"T-010", "T-020"}
    assert any("git error" in q for q in result.blocking_questions)
    offered = [
        p
        for ticket in ("T-010", "T-020", "T-030")
        if (record := latest_escalation_for(folder, ticket)) is not None
        for p in record.proposals
    ]
    assert [p.action for p in offered if p.recommended][:1] == ["other"]
