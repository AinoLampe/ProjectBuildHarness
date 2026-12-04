"""Fake-adapter driven end-to-end tests for Stage 2 (T-190, T-640)."""

import zipfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness.adapters.text import GenerationResult
from harness.core.clock import FrozenClock
from harness.core.errors import DagCycleError, DagReferenceError, EpicClosureError, StageError
from harness.folder import ProjectFolder
from harness.freeze import freeze_spec
from harness.stages.implement import parse_epic_file, parse_ticket_file, plan_build_order
from harness.stages.tickets import TicketsStage
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import epic_json, plan_result, ticket_json, tickets_result

FIXED = datetime(2026, 1, 1, tzinfo=UTC)


def two_epic_script() -> list[GenerationResult | Exception]:
    return [
        plan_result(epic_json("E02", "api", ["E01"]), epic_json("E01", "core")),
        tickets_result(
            ticket_json("010", "scaffolding", "E01", blocks=["020"]),
            ticket_json("020", "core", "E01"),
            ticket_json("030", "types", "E01", depends_on=["010"]),
        ),
        tickets_result(
            ticket_json("040", "routes", "E02", depends_on=["020"]),
            ticket_json("050", "docs", "E02", depends_on=["040"]),
        ),
    ]


def setup_frozen_project(
    tmp_path: Path,
    *,
    phasing_yaml: str = "phases: []\nstop_after_active_phase: false\n",
) -> tuple[ProjectFolder, str]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_guidelines_md, "# Guidelines")
    folder.write_text(folder.spec_phasing_yaml, phasing_yaml)
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    frozen = freeze_spec(folder, FrozenClock(FIXED))
    return folder, frozen.version


def run_stage(
    tmp_path: Path,
    script: Sequence[GenerationResult | Exception],
    *,
    phasing_yaml: str = "phases: []\nstop_after_active_phase: false\n",
) -> tuple[ProjectFolder, FakeTextAdapter]:
    folder, version = setup_frozen_project(tmp_path, phasing_yaml=phasing_yaml)
    adapter = FakeTextAdapter(script=list(script))
    TicketsStage(folder=folder, frozen_version=version, clock=FrozenClock(FIXED)).run(
        folder, adapter, rendered_prompt=""
    )
    return folder, adapter


def test_two_epics_are_written_with_overview_epic_files_and_zip(tmp_path: Path) -> None:
    folder, adapter = run_stage(tmp_path, two_epic_script())

    assert len(adapter.calls) == 3  # 1 epic plan + 1 per epic
    assert [t for t, _ in adapter.templates] == ["epic_plan", "epic_tickets", "epic_tickets"]
    overview = (folder.spec_tickets_dir / "000-overview.md").read_text(encoding="utf-8")
    assert overview.startswith("Overview prose.")
    assert "Build order: E01 -> E02" in overview
    assert "tickets: 010, 020, 030" in overview and "tickets: 040, 050" in overview
    assert (folder.spec_tickets_epics_dir / "E01-core.md").is_file()
    assert (folder.spec_tickets_epics_dir / "E02-api.md").is_file()
    for name in ("010-scaffolding", "020-core", "030-types", "040-routes", "050-docs"):
        assert (folder.spec_tickets_dir / f"{name}.md").is_file()
    with zipfile.ZipFile(folder.root / "tickets.zip") as archive:
        names = set(archive.namelist())
    assert {"000-overview.md", "010-scaffolding.md", "epics/E01-core.md", "epics/E02-api.md"} <= (
        names
    )


def test_build_order_on_disk_is_epic_one_then_epic_two(tmp_path: Path) -> None:
    folder, _adapter = run_stage(tmp_path, two_epic_script())
    specs = [
        parse_ticket_file(p, p.read_text(encoding="utf-8"))
        for p in sorted(folder.spec_tickets_dir.glob("0[1-9]*.md"))
    ]
    epics = [
        parse_epic_file(p, p.read_text(encoding="utf-8"))
        for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
    ]
    assert plan_build_order(specs, epics) == [
        ("E01", ["T-010", "T-020", "T-030"]),
        ("E02", ["T-040", "T-050"]),
    ]


def test_a_single_epic_plan_needs_no_special_casing(tmp_path: Path) -> None:
    folder, adapter = run_stage(
        tmp_path,
        [
            plan_result(epic_json()),
            tickets_result(ticket_json("010", "a"), ticket_json("020", "b", depends_on=["010"])),
        ],
    )
    assert len(adapter.calls) == 2
    assert (folder.spec_tickets_epics_dir / "E01-core.md").is_file()


def test_each_epic_call_sees_only_its_own_epic_and_earlier_goals(tmp_path: Path) -> None:
    _folder, adapter = run_stage(tmp_path, two_epic_script())

    first_prompt, _first_files = adapter.calls[1]
    second_prompt, second_files = adapter.calls[2]
    # first epic: its own epic file, nothing earlier, and not the other epic's file
    assert "The core capability." in first_prompt
    assert "The api capability." not in first_prompt
    assert "(none — this is the first epic)" in first_prompt
    assert "next free number is\n  010" in first_prompt
    # second epic: its own file plus earlier tickets as id + one-line goal only
    assert "The api capability." in second_prompt
    assert "The core capability." not in second_prompt
    assert "- 030 (E01): Implement types." in second_prompt
    assert "### Acceptance criteria" not in second_prompt.split("Tickets already written")[1]
    assert "next free number is\n  040" in second_prompt
    assert set(second_files) == {
        "concept.md",
        "guidelines.md",
        "project-state.md",
        "overview.md",
        "E02.md",
    }


def test_closure_violation_raises_epic_closure_error(tmp_path: Path) -> None:
    script = [
        plan_result(epic_json("E01", "a"), epic_json("E02", "b")),  # E02 declares no dependency
        tickets_result(ticket_json("010", "a", "E01")),
        tickets_result(ticket_json("020", "b", "E02", depends_on=["010"])),
    ]
    with pytest.raises(EpicClosureError, match="E02"):
        run_stage(tmp_path, script)


def test_cyclic_epic_dependencies_raise_dag_cycle_error(tmp_path: Path) -> None:
    script = [plan_result(epic_json("E01", "a", ["E02"]), epic_json("E02", "b", ["E01"]))]
    with pytest.raises(DagCycleError):
        run_stage(tmp_path, script)


def test_cyclic_ticket_dag_raises_dag_cycle_error(tmp_path: Path) -> None:
    script = [
        plan_result(epic_json()),
        tickets_result(
            ticket_json("010", "a", depends_on=["020"]), ticket_json("020", "b", depends_on=["010"])
        ),
    ]
    with pytest.raises(DagCycleError):
        run_stage(tmp_path, script)


def test_unknown_ticket_reference_raises_dag_reference_error(tmp_path: Path) -> None:
    script = [plan_result(epic_json()), tickets_result(ticket_json("010", "a", depends_on=["999"]))]
    with pytest.raises(DagReferenceError, match="999"):
        run_stage(tmp_path, script)


def test_a_ticket_without_tests_is_re_asked_once_then_fails(tmp_path: Path) -> None:
    bad = tickets_result(ticket_json("010", "a", tests=[]))
    folder, version = setup_frozen_project(tmp_path)
    adapter = FakeTextAdapter(script=[plan_result(epic_json()), bad, bad])
    stage = TicketsStage(folder=folder, frozen_version=version, clock=FrozenClock(FIXED))
    with pytest.raises(StageError, match="TicketSet"):
        stage.run(folder, adapter, rendered_prompt="")
    assert len(adapter.calls) == 3  # plan + the ticket call + exactly one bounded re-ask


def test_a_re_ask_can_repair_a_bad_ticket_batch(tmp_path: Path) -> None:
    script = [
        plan_result(epic_json()),
        tickets_result(ticket_json("010", "a", tests=[])),
        tickets_result(ticket_json("010", "a")),
    ]
    folder, adapter = run_stage(tmp_path, script)
    assert len(adapter.calls) == 3
    assert (folder.spec_tickets_dir / "010-a.md").is_file()


def test_a_ticket_naming_the_wrong_epic_is_rejected(tmp_path: Path) -> None:
    script = [plan_result(epic_json("E01", "a")), tickets_result(ticket_json("010", "a", "E07"))]
    with pytest.raises(StageError, match="E07"):
        run_stage(tmp_path, script)


def test_an_epic_without_tickets_is_rejected(tmp_path: Path) -> None:
    script = [plan_result(epic_json()), tickets_result()]
    with pytest.raises(StageError, match="at least one"):
        run_stage(tmp_path, script)


def test_only_active_phase_tickets_are_written(tmp_path: Path) -> None:
    phasing_yaml = (
        "phases:\n"
        "  - id: phase-1\n    name: MVP\n    scope: core\n    active: true\n"
        "  - id: phase-2\n    name: Later\n    scope: extra\n    active: false\n"
        "stop_after_active_phase: true\n"
    )
    script = [
        plan_result(epic_json()),
        tickets_result(
            ticket_json("010", "phase-one", phase="phase-1"),
            ticket_json("020", "phase-two", phase="phase-2"),
        ),
    ]
    folder, _adapter = run_stage(tmp_path, script, phasing_yaml=phasing_yaml)

    assert (folder.spec_tickets_dir / "010-phase-one.md").exists()
    assert not (folder.spec_tickets_dir / "020-phase-two.md").exists()
    # T-540: the deferred ticket is archived, not discarded
    assert (folder.spec_tickets_deferred_phase_dir("phase-2") / "020-phase-two.md").exists()
    with zipfile.ZipFile(folder.root / "tickets.zip") as archive:
        names = set(archive.namelist())
    assert "010-phase-one.md" in names and "020-phase-two.md" not in names


def test_regeneration_feedback_reaches_the_epic_plan_call(tmp_path: Path) -> None:
    folder, version = setup_frozen_project(tmp_path)
    adapter = FakeTextAdapter(script=[*two_epic_script()])
    TicketsStage(
        folder=folder,
        frozen_version=version,
        clock=FrozenClock(FIXED),
        regeneration_feedback="fewer, bigger epics",
    ).run(folder, adapter, rendered_prompt="")
    assert "fewer, bigger epics" in adapter.calls[0][0]


def test_reads_the_frozen_spec_not_a_live_copy(tmp_path: Path) -> None:
    folder, version = setup_frozen_project(tmp_path)
    folder.write_text(folder.spec_concept_md, "# Concept v2 — changed after freeze")
    adapter = FakeTextAdapter(
        script=[plan_result(epic_json()), tickets_result(ticket_json("010", "a"))]
    )
    TicketsStage(folder=folder, frozen_version=version, clock=FrozenClock(FIXED)).run(
        folder, adapter, rendered_prompt=""
    )
    for _prompt, files in adapter.calls:
        assert files["concept.md"] == "# Concept"


def test_stale_frozen_version_is_rejected(tmp_path: Path) -> None:
    folder, old_version = setup_frozen_project(tmp_path)
    folder.write_text(folder.spec_concept_md, "# Concept v2")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    freeze_spec(folder, FrozenClock(FIXED.replace(minute=5)))

    adapter = FakeTextAdapter(script=[plan_result(epic_json())])
    stage = TicketsStage(folder=folder, frozen_version=old_version, clock=FrozenClock(FIXED))
    with pytest.raises(StageError, match="superseded"):
        stage.run(folder, adapter, rendered_prompt="")
