"""Behavioural tests for the increment model and dormant phasing (T-620)."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness.config import load_config
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.journal import (
    DecisionRecord,
    EscalationRecord,
    active_increment,
    read_decisions,
    read_escalations,
    read_increment,
    read_progress,
    read_run_log,
    record_decision,
    record_escalation,
    resolve_escalation,
)
from harness.stages.concept import ConceptStage
from tests.fakes.fake_interview import ALL_READY_JSON, auto_answers
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import single_epic_script
from tests.unit.test_concept_stage import (
    NO_BLOCKING_QUESTIONS,
    READY_CONCEPT_WITH_PHASING,
    gen,
)
from tests.unit.test_orchestrator import (
    CONFIG_YAML,
    READY_CONCEPT,
    setup_orchestrator,
)

FIXED = datetime(2026, 1, 1, tzinfo=UTC)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_first_run_creates_inc_0001_with_the_requirements_hash(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = setup_orchestrator(tmp_path)
    notices: list[str] = []
    orchestrator.on_notice = notices.append

    orchestrator.run()

    record = read_increment(folder)
    assert record is not None
    assert record.id == "inc-0001"
    assert record.requirements_sha256 == sha("build a thing")
    assert notices == ["starting increment inc-0001"]


def test_unchanged_requirements_make_zero_adapter_calls_on_the_second_run(
    tmp_path: Path,
) -> None:
    orchestrator, folder, text_adapter, coding_agent = setup_orchestrator(tmp_path)
    orchestrator.run()
    calls = (len(text_adapter.calls), len(coding_agent.calls))
    before = read_increment(folder)

    orchestrator.run()

    assert (len(text_adapter.calls), len(coding_agent.calls)) == calls
    assert read_increment(folder) == before


def _complete_first_increment(tmp_path: Path):  # noqa: ANN202
    orchestrator, folder, _text, _coding = setup_orchestrator(tmp_path)
    orchestrator.run()
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "thing.py").write_text("x = 1\n", encoding="utf-8")
    return orchestrator, folder


def test_changed_requirements_archive_the_old_spec_and_start_inc_0002(tmp_path: Path) -> None:
    orchestrator, folder = _complete_first_increment(tmp_path)
    lock_versions = [p.name for p in folder.spec_lock_dir.iterdir()]
    assert read_progress(folder)
    folder.write_text(folder.requirements_md, "build another thing")
    # script for the next increment's text stages + an inspector for the survey
    from tests.fakes.fake_inspector import FakeInspector, inspect_result
    from tests.unit.test_orchestrator import (
        CONSOLIDATION_NO_CONFLICT,
        GUIDELINES_TEXT,
        NO_BLOCKING,
    )

    text = FakeTextAdapter(
        script=[
            gen(NO_BLOCKING),
            gen(READY_CONCEPT),
            gen(NO_BLOCKING),
            gen(ALL_READY_JSON),
            gen(GUIDELINES_TEXT),
            gen(CONSOLIDATION_NO_CONFLICT),
            *single_epic_script(),
        ]
    )
    orchestrator.concept_adapter = orchestrator.guidelines_adapter = text
    orchestrator.tickets_adapter = text
    from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok

    orchestrator.coding_adapter = FakeCodingAgent(
        [
            ScriptedRun(agent_ok("impl 2")),
            ScriptedRun(agent_ok("no drift")),
        ]
    )
    inspector = FakeInspector([inspect_result()])
    orchestrator.inspector_adapter = inspector

    orchestrator.run()

    archive = folder.spec_history_increment_dir("inc-0001")
    for name in ("concept.md", "guidelines.md", "open-questions.md", "phasing.yaml"):
        assert (archive / "spec" / name).is_file(), name
    assert (archive / "spec" / "project-state.md").is_file()
    assert (archive / "spec" / "tickets" / "000-overview.md").is_file()
    assert (archive / "tickets.zip").is_file()
    assert (archive / "journal" / "progress.json").is_file()
    assert sorted(p.name for p in (archive / "spec" / ".lock").iterdir()) == sorted(lock_versions)
    archived_record = (archive / "increment.json").read_text(encoding="utf-8")
    assert '"archived"' in archived_record
    # src/ untouched and surveyed as an existing project
    assert (tmp_path / "src" / "thing.py").read_text(encoding="utf-8") == "x = 1\n"
    assert len(inspector.prompts) == 1
    assert "Python" in inspector.prompts[0]
    assert read_increment(folder) is not None and active_increment(folder) == "inc-0002"
    # progress restarted and the decision is tagged with the new increment
    assert {e.ticket for e in read_progress(folder)} == {
        "T-010",
        "E01::close",
        "__final_acceptance__",
    }
    moved = [d for d in read_decisions(folder) if "increment inc-0002 started" in d.resolution]
    assert len(moved) == 1 and moved[0].increment == "inc-0002"
    assert not list(folder.spec_history_dir.glob("*/src"))  # nothing but spec/journal moved


def test_changed_requirements_with_an_open_escalation_halts_cleanly(tmp_path: Path) -> None:
    orchestrator, folder = _complete_first_increment(tmp_path)
    record_escalation(
        folder,
        EscalationRecord(timestamp=FIXED, kind="review_exhausted", ticket="T-010", context="stuck"),
    )
    folder.write_text(folder.requirements_md, "something else entirely")

    result = orchestrator.run()

    assert result.halted and result.halt_reason == "escalation"
    assert "T-010" in result.warnings[0]
    assert not folder.spec_history_dir.exists()  # nothing archived
    assert folder.spec_concept_md.exists()
    assert active_increment(folder) == "inc-0001"


def test_resolved_escalation_does_not_block_a_new_increment(tmp_path: Path) -> None:
    orchestrator, folder = _complete_first_increment(tmp_path)
    record_escalation(
        folder,
        EscalationRecord(timestamp=FIXED, kind="ambiguity", ticket="T-010", context="q"),
    )
    resolve_escalation(folder, "T-010", "answer", FIXED)
    folder.write_text(folder.requirements_md, "changed")
    # the later stages need scripts; the point here is that archiving proceeds
    with pytest.raises(Exception):  # noqa: B017, PT011 -- fakes run dry after archiving
        orchestrator.run()
    assert (folder.spec_history_increment_dir("inc-0001") / "spec" / "concept.md").is_file()


def test_records_written_during_a_run_carry_the_active_increment(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = setup_orchestrator(tmp_path)
    orchestrator.run()
    assert {e.increment for e in read_run_log(folder)} == {"inc-0001"}
    assert {e.increment for e in read_progress(folder)} == {"inc-0001"}


def test_old_journal_records_without_an_increment_still_load(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_json_atomic(
        folder.journal_decisions_json,
        [{"timestamp": FIXED.isoformat(), "conflict": "c", "resolution": "r", "reasoning": "w"}],
    )
    assert read_decisions(folder)[0].increment is None
    record_decision(
        folder,
        DecisionRecord(timestamp=FIXED, conflict="c2", resolution="r2", reasoning="w2"),
    )
    assert [d.increment for d in read_decisions(folder)] == [None, None]
    assert read_escalations(folder) == []


def test_default_policy_is_single_and_the_unchanged_v0_policy_is_opt_in(tmp_path: Path) -> None:
    (tmp_path / "harness.config.yaml").write_text(CONFIG_YAML, encoding="utf-8")
    assert load_config(tmp_path / "harness.config.yaml").implementation.phasing == "single"


def _concept_stage(
    tmp_path: Path, policy: str, script: list[str]
) -> tuple[ConceptStage, FakeTextAdapter, ProjectFolder]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "# Project state")
    adapter = FakeTextAdapter(script=[gen(t) for t in script])
    stage = ConceptStage(folder=folder, max_rounds=3, ask_user=auto_answers, phasing_policy=policy)
    return stage, adapter, folder


def test_single_policy_instruction_is_rendered_into_the_concept_prompt(tmp_path: Path) -> None:
    stage, adapter, folder = _concept_stage(
        tmp_path,
        "single",
        [NO_BLOCKING_QUESTIONS, READY_CONCEPT, NO_BLOCKING_QUESTIONS, ALL_READY_JSON],
    )
    stage.run(folder, adapter, "")
    write_prompt = adapter.calls[1][0]
    assert "Declare **no** phasing" in write_prompt
    assert (
        folder.read_text(folder.spec_phasing_yaml) == "phases: []\nstop_after_active_phase: false\n"
    )


def test_single_policy_re_asks_exactly_once_when_the_concept_declares_phases(
    tmp_path: Path,
) -> None:
    stage, adapter, folder = _concept_stage(
        tmp_path,
        "single",
        [
            NO_BLOCKING_QUESTIONS,
            READY_CONCEPT_WITH_PHASING,
            NO_BLOCKING_QUESTIONS,
            ALL_READY_JSON,
            READY_CONCEPT,
        ],
    )
    stage.run(folder, adapter, "")
    assert adapter.templates[-1][0] == "concept_revise"
    assert "single-phase" in adapter.calls[-1][0]
    assert len(adapter.calls) == 5
    assert "phases: []" in (folder.read_text(folder.spec_phasing_yaml) or "")


def test_single_policy_raises_when_the_concept_is_still_phased_after_the_re_ask(
    tmp_path: Path,
) -> None:
    stage, adapter, folder = _concept_stage(
        tmp_path,
        "single",
        [
            NO_BLOCKING_QUESTIONS,
            READY_CONCEPT_WITH_PHASING,
            NO_BLOCKING_QUESTIONS,
            ALL_READY_JSON,
            READY_CONCEPT_WITH_PHASING,
        ],
    )
    with pytest.raises(StageError, match="single"):
        stage.run(folder, adapter, "")


def test_concept_decides_keeps_the_v0_phasing_behaviour(tmp_path: Path) -> None:
    stage, adapter, folder = _concept_stage(
        tmp_path,
        "concept_decides",
        [NO_BLOCKING_QUESTIONS, READY_CONCEPT_WITH_PHASING, NO_BLOCKING_QUESTIONS, ALL_READY_JSON],
    )
    stage.run(folder, adapter, "")
    assert "phase-1" in (folder.read_text(folder.spec_phasing_yaml) or "")
    assert "Evaluate whether the requirements imply phasing" in adapter.calls[1][0]
