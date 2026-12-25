"""PBH-45 in parallel mode: the escalated code is kept, so a waive finishes the
ticket without another round there too."""

from pathlib import Path

from harness.journal import choose_proposal, read_progress
from tests.fakes.fake_parallel import ParallelAgent, UnitReviewer
from tests.test_e2e_parallel import PARALLEL_CONFIG, build, clean_files
from tests.test_e2e_pipeline import FIXED


def test_a_waived_ticket_is_merged_without_another_round(tmp_path: Path) -> None:
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
    assert orchestrator.run().warnings
    # a run without an answer must not lose the kept code
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent({}))
    orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
    assert orchestrator.run().warnings
    choose_proposal(folder, "T-010", 2, FIXED)

    agent = ParallelAgent({})
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, agent)
    assert not orchestrator.run().halted

    assert "T-010" not in {unit for _kind, unit, _dir, _prompt in agent.calls}
    assert "T-010" in {e.ticket for e in read_progress(folder)}
    assert (folder.root / "src" / "alpha.py").is_file()
