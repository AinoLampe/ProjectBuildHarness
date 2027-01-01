"""PBH-83: what the first run with a real model showed."""

from pathlib import Path

from harness.stages.implement import _parse_test_paths  # pyright: ignore[reportPrivateUsage]
from tests.fakes.configs import PARALLEL_CONFIG
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.pipeline import build
from tests.fakes.scripts import clean_files

TICKET = """# Roman numerals

#### Tests
- to_roman(1987) returns "MCMLXXXVII"
- a number outside 1 to 3999 raises ValueError

### Epic
E01

### Tests
- tests/test_roman.py

### Connections
- depends on:
"""


def test_only_the_tests_section_names_test_files() -> None:
    assert _parse_test_paths(TICKET) == ["tests/test_roman.py"]
    # a section of that name in the body comes before the harness's own
    body = TICKET.replace("#### Tests", "### Tests")
    assert _parse_test_paths(body) == ["tests/test_roman.py"]
    assert _parse_test_paths("#### Tests\n- it works\n") == []


def test_a_parallel_run_with_an_open_question_says_that_it_needs_input(tmp_path: Path) -> None:
    orchestrator, folder = build(tmp_path, PARALLEL_CONFIG, ParallelAgent(clean_files()))
    orchestrator.reviewer_adapter = UnitReviewer(failing={"T-010"})

    result = orchestrator.run()

    assert result.halted and result.halt_reason == "escalation"
    assert "implement" not in result.completed_stages
    assert any("T-010" in warning for warning in result.warnings)
    assert (folder.root / "src" / "beta.py").is_file()  # independent work is finished
