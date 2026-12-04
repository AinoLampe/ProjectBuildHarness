"""Behavioural tests for Stage 0b, the project survey (T-610)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harness.contracts import ProjectSurvey
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.journal import read_decisions
from harness.stages.survey import (
    SurveyStage,
    build_inventory,
    detect_suggested_checks,
    is_greenfield,
    read_survey_mode,
    render_project_state_md,
)
from tests.fakes.fake_inspector import FakeInspector, inspect_result

FIXED = datetime(2026, 1, 1, tzinfo=UTC)


def make_folder(tmp_path: Path) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    return folder


def seed_existing_project(root: Path) -> None:
    (root / "src" / "app").mkdir(parents=True)
    (root / "src" / "app" / "main.py").write_text("print('hi')\nx = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_main.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (root / "node_modules" / "left-pad").mkdir(parents=True)
    (root / "node_modules" / "left-pad" / "index.js").write_text("x", encoding="utf-8")


def test_a_folder_with_only_harness_owned_files_is_greenfield(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    folder.write_text(folder.harness_config_yaml, "x: 1")
    folder.write_text(folder.spec_concept_md, "# c")
    folder.write_text(folder.journal_run_log, "")
    assert is_greenfield(tmp_path)


def test_any_other_file_makes_the_folder_an_existing_project(tmp_path: Path) -> None:
    make_folder(tmp_path)
    (tmp_path / "README.md").write_text("hi", encoding="utf-8")
    assert not is_greenfield(tmp_path)


def test_inventory_lists_directories_languages_manifests_and_test_dirs(tmp_path: Path) -> None:
    make_folder(tmp_path)
    seed_existing_project(tmp_path)

    inventory = build_inventory(tmp_path)

    assert inventory.directories == {"src": 1, "tests": 1}
    assert inventory.languages == {"Python": 1.0}  # node_modules excluded
    assert inventory.manifests == ["pyproject.toml"]
    assert inventory.test_dirs == ["tests"]
    assert "requirements.md" in inventory.root_files
    assert detect_suggested_checks(inventory) == ["pytest", "ruff check .", "pyright"]


def test_inventory_excludes_spec_journal_and_tool_directories(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    folder.write_text(folder.spec_concept_md, "# concept")
    folder.write_text(folder.journal_run_log, "log")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.py").write_text("x", encoding="utf-8")
    inventory = build_inventory(tmp_path)
    assert inventory.total_files == 1  # requirements.md only


def test_inventory_reports_prior_increments_from_history(tmp_path: Path) -> None:
    make_folder(tmp_path)
    (tmp_path / "spec" / ".history" / "inc-0001").mkdir(parents=True)
    assert build_inventory(tmp_path).prior_increments == ["inc-0001"]


def test_greenfield_run_writes_both_files_and_makes_no_adapter_call(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    inspector = FakeInspector()
    stage = SurveyStage(folder=folder, clock=FrozenClock(FIXED))

    stage.run(folder, inspector, rendered_prompt="")

    assert inspector.prompts == []
    assert read_survey_mode(folder) == "greenfield"
    assert "greenfield" in (folder.read_text(folder.spec_project_state_md) or "")


def test_existing_run_makes_exactly_one_inspect_call_and_renders_the_summary(
    tmp_path: Path,
) -> None:
    folder = make_folder(tmp_path)
    seed_existing_project(tmp_path)
    inspector = FakeInspector([inspect_result()])

    SurveyStage(folder=folder, clock=FrozenClock(FIXED)).run(folder, inspector, "")

    assert len(inspector.prompts) == 1
    assert "pyproject.toml" in inspector.prompts[0]  # the inventory is in the prompt
    markdown = folder.read_text(folder.spec_project_state_md) or ""
    assert "Layered Python service" in markdown
    assert read_survey_mode(folder) == "existing"


def test_the_survey_json_is_byte_identical_for_identical_input(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    seed_existing_project(tmp_path)
    stage = SurveyStage(folder=folder, clock=FrozenClock(FIXED))

    stage.run(folder, FakeInspector([inspect_result()]), "")
    first = folder.spec_project_state_json.read_bytes()
    stage.run(folder, FakeInspector([inspect_result()]), "")

    assert folder.spec_project_state_json.read_bytes() == first
    parsed = ProjectSurvey.model_validate(json.loads(first))
    assert parsed.suggested_checks[0] == "pytest"


def test_an_invalid_summary_becomes_an_empty_summary_and_a_decision(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    seed_existing_project(tmp_path)
    inspector = FakeInspector([inspect_result("not json at all")])

    SurveyStage(folder=folder, clock=FrozenClock(FIXED)).run(folder, inspector, "")

    assert len(inspector.prompts) == 1  # no re-ask process for agent output
    assert read_survey_mode(folder) == "existing"
    decisions = read_decisions(folder)
    assert len(decisions) == 1
    assert "invalid" in decisions[0].conflict


def test_mode_existing_on_a_greenfield_folder_forces_the_model_call(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    inspector = FakeInspector([inspect_result()])

    SurveyStage(folder=folder, clock=FrozenClock(FIXED), mode="existing").run(folder, inspector, "")

    assert len(inspector.prompts) == 1
    assert len(read_decisions(folder)) == 1


def test_mode_greenfield_on_a_non_empty_folder_skips_the_call_and_records_a_decision(
    tmp_path: Path,
) -> None:
    folder = make_folder(tmp_path)
    seed_existing_project(tmp_path)
    inspector = FakeInspector()

    SurveyStage(folder=folder, clock=FrozenClock(FIXED), mode="greenfield").run(
        folder, inspector, ""
    )

    assert inspector.prompts == []
    assert read_survey_mode(folder) == "greenfield"
    assert len(read_decisions(folder)) == 1


def test_matching_explicit_mode_records_no_decision(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    SurveyStage(folder=folder, clock=FrozenClock(FIXED), mode="greenfield").run(
        folder, FakeInspector(), ""
    )
    assert read_decisions(folder) == []


def test_render_for_greenfield_is_a_one_line_note() -> None:
    markdown = render_project_state_md(ProjectSurvey(mode="greenfield"))
    assert "greenfield" in markdown
    assert len(markdown.strip().splitlines()) <= 3


@pytest.mark.parametrize("mode", ["greenfield", "existing"])
def test_read_survey_mode_is_none_before_the_survey_ran(tmp_path: Path, mode: str) -> None:
    assert read_survey_mode(ProjectFolder(tmp_path)) is None
