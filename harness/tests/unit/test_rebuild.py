"""PBH-38: results belong to the tickets they were made from."""

from pathlib import Path

import pytest

from harness.adapters.text import GenerationResult
from harness.completion import is_rebuild
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.journal import read_progress
from harness.orchestrator import Orchestrator
from harness.stages.implement import EpicSpec, ImplementStage
from tests.fakes.fake_parallel import ParallelAgent, RootSandbox
from tests.fakes.fake_text import FakeTextAdapter
from tests.test_e2e_parallel import (
    PARALLEL_CONFIG,
    UNITS,
    build,
    clean_files,
    two_ticket_script,
)
from tests.test_e2e_pipeline import CONFIG_YAML, FIXED, AlwaysPassReviewer

_MODES = pytest.mark.parametrize("parallel", [False, True], ids=["sequential", "parallel"])


def _rebuild_script() -> list[GenerationResult | Exception]:
    return two_ticket_script()[-2:]


def _finished_project(tmp_path: Path, parallel: bool) -> str:
    config = PARALLEL_CONFIG if parallel else CONFIG_YAML
    orchestrator, folder = build(tmp_path, config, ParallelAgent(clean_files()))
    assert not orchestrator.run().halted
    assert not is_rebuild(folder)
    return config


def _second_run(
    tmp_path: Path, config: str, script: list[GenerationResult | Exception]
) -> tuple[Orchestrator, ProjectFolder, ParallelAgent]:
    agent = ParallelAgent({})
    orchestrator, folder = build(tmp_path, config, agent)
    text = FakeTextAdapter(script=script)
    orchestrator.concept_adapter = text
    orchestrator.guidelines_adapter = text
    orchestrator.tickets_adapter = text
    return orchestrator, folder, agent


def _assert_all_built_again(folder: ProjectFolder, agent: ParallelAgent) -> None:
    assert {unit for _kind, unit, _dir, _prompt in agent.calls} >= {"T-010", "T-020"}
    assert all("## Rebuild" in prompt for _k, unit, _d, prompt in agent.calls if unit == "T-010")
    assert sorted(e.ticket for e in read_progress(folder)) == sorted(UNITS)
    old = list(folder.spec_invalidated_dir.glob("*/journal"))
    assert any((path / "progress.json").is_file() for path in old)
    assert any(list((path / "tickets" / "T-010").glob("round-*-review.json")) for path in old)


@_MODES
def test_a_changed_concept_implements_everything_again(tmp_path: Path, parallel: bool) -> None:
    config = _finished_project(tmp_path, parallel)
    concept = ProjectFolder(tmp_path / "project").spec_concept_md
    concept.write_text(concept.read_text("utf-8") + "\nAlso export CSV.\n", encoding="utf-8")

    orchestrator, folder, agent = _second_run(tmp_path, config, _rebuild_script())
    assert not orchestrator.run().halted

    _assert_all_built_again(folder, agent)


@_MODES
@pytest.mark.parametrize("stage", ["tickets", "implement"])
def test_run_from_implements_everything_again(tmp_path: Path, parallel: bool, stage: str) -> None:
    config = _finished_project(tmp_path, parallel)

    orchestrator, folder, agent = _second_run(tmp_path, config, _rebuild_script())
    orchestrator.invalidate_from(stage)
    assert not orchestrator.run().halted

    _assert_all_built_again(folder, agent)


@_MODES
def test_an_unchanged_project_repeats_no_finished_unit(tmp_path: Path, parallel: bool) -> None:
    config = _finished_project(tmp_path, parallel)

    orchestrator, folder, agent = _second_run(tmp_path, config, [])
    assert not orchestrator.run().halted

    assert agent.calls == []
    assert not is_rebuild(folder)


@pytest.mark.parametrize("rebuild", [False, True])
def test_a_green_acceptance_baseline_is_a_finding_only_in_a_first_build(
    tmp_path: Path, rebuild: bool
) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_epic_acceptance_dir("E01") / "test_e01.py", "def test(): ...\n")
    stage = ImplementStage(
        folder=folder,
        frozen_version="v1",
        clock=FrozenClock(FIXED),
        sandbox=RootSandbox(tmp_path),  # every command is green
        reviewer=AlwaysPassReviewer(),
    )
    stage._rebuild = rebuild  # pyright: ignore[reportPrivateUsage]
    epic = EpicSpec(id="E01", path=tmp_path, depends_on_epics=[], ticket_ids=[], scenarios=[])

    _objective, findings = stage._acceptance_objective(epic)  # pyright: ignore[reportPrivateUsage]

    assert [f.id for f in findings] == ([] if rebuild else ["F-OBJ-B1"])
