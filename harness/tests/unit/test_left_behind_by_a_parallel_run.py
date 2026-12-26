"""What an earlier parallel run leaves behind must not cost the next run its work."""

from pathlib import Path

import pytest

from harness.journal import (
    EscalationRecord,
    choose_proposal,
    latest_escalation_for,
    read_progress,
    record_escalation,
    resolve_escalation,
)
from harness.stages import parallel
from harness.workspace import Workspace
from tests.fakes.fake_parallel import ParallelAgent, UnitReviewer
from tests.test_e2e_parallel import PARALLEL_CONFIG, build, clean_files
from tests.test_e2e_pipeline import FIXED
from tests.unit.test_parallel import (
    CONFLICT_FILES,
    make_project,
    make_stage,
    progress_tickets,
    shared_first,
)
from tests.unit.test_sequential_held_back import _hold_back  # pyright: ignore[reportPrivateUsage]


def test_an_open_merge_escalation_costs_no_new_implementation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})

    def killed(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        # between the resolver's escalation and the line that supersedes it
        patch.setattr(parallel, "resolve_escalation", killed)
        agent = ParallelAgent(CONFLICT_FILES, after=shared_first(folder))
        stage = make_stage(folder, version, reviewer=UnitReviewer({"T-020::merge"}))
        with pytest.raises(KeyboardInterrupt):
            stage.run(folder, agent, rendered_prompt="")

    waiting = ParallelAgent(CONFLICT_FILES)
    result = make_stage(folder, version).run(folder, waiting, rendered_prompt="")
    assert any("T-020::merge" in q for q in result.blocking_questions)
    assert waiting.calls == []

    resolve_escalation(folder, "T-020::merge", "keep both values", FIXED)
    make_stage(folder, version).run(folder, ParallelAgent(CONFLICT_FILES), rendered_prompt="")
    assert "T-020" in progress_tickets(folder)


def test_an_open_merge_escalation_keeps_the_held_back_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, version = _hold_back(tmp_path, monkeypatch)
    record_escalation(
        folder,
        EscalationRecord(
            timestamp=FIXED, kind="merge_conflict", ticket="T-010::merge", context="open"
        ),
    )
    agent = ParallelAgent({})

    make_stage(folder, version).run(folder, agent, rendered_prompt="")

    assert "T-010" not in {call[1] for call in agent.calls}
    assert Workspace(folder.root).has_branch("harness/pending-T-010")
    assert (folder.journal_unit_dir("T-010") / "pending-merge.json").is_file()


def test_accepting_a_later_escalation_does_not_bring_back_rejected_code(tmp_path: Path) -> None:
    def run(agent: ParallelAgent) -> None:
        orchestrator, _folder = build(tmp_path, PARALLEL_CONFIG, agent)
        orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
        orchestrator.run()

    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
    orchestrator.run()
    resolve_escalation(folder, "T-010", "throw that away and do it differently", FIXED)
    run(ParallelAgent({}))  # the new attempt changes nothing and is escalated too
    choose_proposal(folder, "T-010", 2, FIXED)
    run(ParallelAgent({}))

    # the waive holds for the attempt it was about, which changed nothing
    assert "T-010" in {e.ticket for e in read_progress(folder)}
    assert "src/alpha.py" not in Workspace(folder.root).git("ls-files"), "rejected code merged"
    assert "harness/escalated-T-010" in Workspace(folder.root).git("branch", "--list", "harness/*")


def test_accepted_code_that_no_longer_merges_is_not_counted_as_done(tmp_path: Path) -> None:
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
    orchestrator.run()
    choose_proposal(folder, "T-010", 2, FIXED)
    # the project moved on where the accepted code wants to go
    git = Workspace(folder.root).git
    (folder.root / "src").mkdir(exist_ok=True)
    (folder.root / "src" / "alpha.py").write_text("something else\n", encoding="utf-8")
    git("add", "src/alpha.py")
    git("commit", "-q", "-m", "by hand")

    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent({}))
    orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
    told: list[str] = []
    orchestrator.on_notice = told.append
    orchestrator.on_warning = told.append
    result = orchestrator.run()

    assert "T-010" not in {e.ticket for e in read_progress(folder)}
    assert any("no longer merges" in message for message in [*told, *result.warnings])
    # nor does the waive come back with the next question
    escalation = latest_escalation_for(folder, "T-010")
    assert escalation is not None and escalation.resolution is None
    assert escalation.closed == []
