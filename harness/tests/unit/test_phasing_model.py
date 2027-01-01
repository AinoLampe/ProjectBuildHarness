"""The typed model of `phasing.yaml` (PBH-100)."""

from pathlib import Path

import pytest

from harness.config import load_config
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.phase_activation import PhaseRefused, activate_phase
from harness.phases import parse_phasing, sync_phasing
from tests.fakes.configs import CONFIG_YAML

PHASES = (
    "phases:\n- id: a\n  active: true\n{extra}- id: b\n  active: false\n"
    "stop_after_active_phase: true\n"
)


def test_the_model_names_the_active_and_the_next_phase() -> None:
    phasing = parse_phasing(PHASES.format(extra=""))

    assert phasing.well_formed and phasing.declares_phases and phasing.stop_after_active_phase
    assert phasing.active is not None and phasing.active.id == "a"
    assert phasing.next is not None and phasing.next.id == "b"


def test_without_an_active_phase_the_first_one_is_next() -> None:
    phasing = parse_phasing("phases:\n- id: a\n  name: First\n  scope: core\n")

    assert phasing.active is None
    assert phasing.next is not None
    assert (phasing.next.name, phasing.next.scope) == ("First", "core")


@pytest.mark.parametrize("text", ["- a\n", "just text\n", "phases: abc\n", "phases: [x]\n"])
def test_what_is_not_a_phase_is_skipped_and_marked(text: str) -> None:
    phasing = parse_phasing(text)

    assert not phasing.well_formed
    assert phasing.phases == []


@pytest.mark.parametrize("extra", ["-\n", "- junk\n"])
def test_a_stray_entry_activates_and_writes_nothing(tmp_path: Path, extra: str) -> None:
    folder = ProjectFolder(tmp_path)
    folder.spec_dir.mkdir(parents=True)
    text = PHASES.format(extra=extra)
    folder.write_text(folder.spec_phasing_yaml, text)
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML + "  phasing: concept_decides\n")
    config = load_config(folder.harness_config_yaml)

    with pytest.raises(PhaseRefused, match="no phase to activate"):
        activate_phase(folder, config)

    assert folder.spec_phasing_yaml.read_text(encoding="utf-8") == text


def test_an_approved_concept_does_not_overwrite_a_file_it_cannot_read(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.spec_dir.mkdir(parents=True)
    folder.write_text(folder.spec_concept_md, "# C\n\n## Phasing\nNo phasing is needed.\n")
    folder.write_text(folder.spec_phasing_yaml, "phases: [junk]\n")

    with pytest.raises(StageError, match="not a phase"):
        sync_phasing(folder, "single")

    assert folder.spec_phasing_yaml.read_text(encoding="utf-8") == "phases: [junk]\n"
