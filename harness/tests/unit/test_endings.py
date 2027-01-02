"""What is offered after a run has ended, and the run log of the page (PBH-91)."""

import json
from pathlib import Path
from typing import Any, cast, get_args

import pytest
from typer.testing import CliRunner

from harness import cli
from harness.outcome import EXIT_CODES, Kind
from harness.ui import endings
from harness.ui.form import GROUPS
from harness.ui.progress import run_log
from tests.fakes.worker_project import INTERACTIVE, project

STAGES = [None, "requirements", "survey", "concept", "guidelines", "tickets", "implement"]
PROGRESS: dict[str, Any] = {"started": True, "state": {"escalations": []}, "next_phase": None}


def told(root: Path, kind: str, **changed: Any) -> list[dict[str, Any]]:
    state: dict[str, Any] = {
        "stage": "concept",
        "messages": ["why it ended"],
        "progress": PROGRESS,
        "missing": [],
        "holder": None,
    } | changed
    described = endings.describe(kind, project=root, **state)
    assert described["explanation"]
    return cast("list[dict[str, Any]]", described["options"])


def actions(options: list[dict[str, Any]]) -> list[str]:
    return [option["action"] for option in options]


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("kind", sorted(EXIT_CODES))
def test_every_ending_explains_itself_and_offers_only_what_works(
    tmp_path: Path, kind: str, stage: str | None
) -> None:
    root = project(tmp_path, INTERACTIVE)

    options = told(root, kind, stage=stage)
    assert options
    assert all(option["label"] and option["effect"] for option in options)
    assert stage is not None or "rebuild" not in actions(options)

    # without the requirements or while another run holds the project
    assert {"resume", "rebuild"}.isdisjoint(actions(told(root, kind, missing=["requirements"])))
    held = actions(told(root, kind, holder="another run"))
    assert held and set(held) <= {"log", "copy", "answer"}

    # nothing that is not there: no rebuild of a new project, nothing to answer
    empty = {"started": False, "state": None, "next_phase": None}
    assert {"rebuild", "answer", "phase"}.isdisjoint(actions(told(root, kind, progress=empty)))


@pytest.mark.parametrize(
    ("kind", "first"),
    [
        ("unusable_answer", "Try again"),
        ("usage_limit", "Continue the run"),
        ("budget_reached", "Open the budget settings"),
        ("rejected_twice", "Edit the requirements"),
        ("stopped", "Continue the run"),
    ],
)
def test_the_recommended_option_comes_first(tmp_path: Path, kind: str, first: str) -> None:
    assert told(project(tmp_path, INTERACTIVE), kind)[0]["label"] == first


def test_a_rebuild_says_whether_earlier_answers_are_asked_again(tmp_path: Path) -> None:
    root = project(tmp_path, INTERACTIVE)

    for stage, again in (("survey", True), ("concept", True), ("tickets", False)):
        rebuild = next(o for o in told(root, "stopped", stage=stage) if o["action"] == "rebuild")
        assert ("asked again" in rebuild["effect"]) is again
        assert rebuild["command"].endswith(f"--from {rebuild['target']}")


def test_open_questions_and_the_next_phase_are_offered(tmp_path: Path) -> None:
    root = project(tmp_path, INTERACTIVE)
    open_questions = PROGRESS | {"state": {"escalations": [{"ticket": "T-010"}]}}
    waiting = PROGRESS | {"next_phase": {"id": "P2", "name": "Sharing"}}

    assert actions(told(root, "escalation", progress=open_questions))[0] == "answer"
    boundary = told(root, "phase_boundary", progress=waiting)
    assert (boundary[0]["action"], boundary[0]["target"]) == ("phase", "P2")
    assert "resume" not in actions(boundary)
    assert actions(told(root, "phase_boundary"))[0] == "resume"


def test_the_group_of_an_invalid_setting_is_opened(tmp_path: Path) -> None:
    root = project(tmp_path, INTERACTIVE)
    config = root / "harness.config.yaml"
    good = config.read_text(encoding="utf-8")
    for field, group in (
        ("budget:\n  max_usd_per_run: nope\n", "budget"),
        ("sandbox:\n  network: nope\n", "sandbox"),
    ):
        section = field.split(":")[0]
        kept = [block for block in good.split("\n\n") if not block.startswith(f"{section}:")]
        config.write_text("\n\n".join(kept) + f"\n{field}", encoding="utf-8")
        option = told(root, "invalid_config")[0]
        assert (option["action"], option["target"]) == ("settings", group)

    config.write_text(good, encoding="utf-8")
    option = told(root, "invalid_config", messages=["budget.max_usd_per_run is too low"])[0]
    assert option["target"] == "budget"


@pytest.mark.parametrize(
    ("field", "group"),
    [
        ("models.concept", "models"),
        ("runtime.backend", "models"),
        ("sandbox.image", "sandbox"),
        ("budget", "budget"),
        ("something.else", "models"),
    ],
)
def test_every_field_has_a_group(field: str, group: str) -> None:
    assert endings.settings_group(field) == group
    assert group in GROUPS


def line(stage: str, model: str = "m") -> str:
    entry = {
        "timestamp": "2026-01-01T10:00:00Z",
        "stage": stage,
        "provider_or_agent": "a",
        "model": model,
        "prompt_template": "t",
        "prompt_version": "1",
        "input_tokens": 1,
        "output_tokens": 2,
        "estimated_cost_usd": 0.5,
        "wall_time_s": 1.0,
    }
    return json.dumps(entry) + "\n"


def test_the_run_log_shows_the_entries_of_harness_log_newest_first(tmp_path: Path) -> None:
    root = project(tmp_path, INTERACTIVE)
    assert run_log(root) == {"entries": [], "problem": None}
    path = root / "journal" / "run.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(line("concept") + line("tickets"), encoding="utf-8")

    found = run_log(root)
    printed = CliRunner().invoke(cli.app, ["log", "--project", str(root)])
    stages = [entry["stage"] for entry in found["entries"]]
    assert stages == ["tickets", "concept"]
    assert [row.split()[1] for row in printed.output.splitlines()] == ["[concept]", "[tickets]"]


def test_a_damaged_run_log_does_not_break_the_page(tmp_path: Path) -> None:
    root = project(tmp_path, INTERACTIVE)
    path = root / "journal" / "run.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    secret = "sk-ant-" + "a1B2c3D4" * 4
    text = "nonsense\n" + line("concept", model=secret) + '{"half a li'
    path.write_text(text, encoding="utf-8")

    found = run_log(root)
    assert [entry["stage"] for entry in found["entries"]] == ["concept"]
    assert secret not in str(found)
    # the unfinished last line of a running run is not damage
    assert found["problem"] == "1 line(s) of the run log are damaged and not shown"


def test_try_again_says_what_it_repeats_in_that_stage(tmp_path: Path) -> None:
    root = project(tmp_path, INTERACTIVE)

    assert "last step" in told(root, "unusable_answer", stage="concept")[0]["effect"]
    assert "tickets stage again" in told(root, "unusable_answer", stage="tickets")[0]["effect"]


@pytest.mark.parametrize(("ticket", "which"), [("T-010", " --ticket T-010 "), (None, None)])
def test_the_resolve_command_names_a_ticket_only_if_there_is_one(
    tmp_path: Path, ticket: str | None, which: str | None
) -> None:
    open_questions = PROGRESS | {"state": {"escalations": [{"ticket": ticket}]}}
    option = told(project(tmp_path, INTERACTIVE), "escalation", progress=open_questions)[0]

    command = option["command"]
    assert which in command if which else "--ticket" not in command


def test_every_kind_of_ending_has_its_entry() -> None:
    assert set(endings.ENDINGS) == set(get_args(Kind))
    assert all(e.headline and e.explanation for e in endings.ENDINGS.values())
