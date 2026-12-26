"""PBH-39: GitHub only reads workflows from `.github/workflows/` in the repository
root, so the CI workflow has to live there and run its steps inside `harness/`."""

from pathlib import Path
from typing import Any, cast

import yaml

HARNESS_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = HARNESS_DIR.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _jobs() -> dict[str, Any]:
    workflow = cast(dict[str, Any], yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    return cast(dict[str, Any], workflow["jobs"])


def _job() -> dict[str, Any]:
    return cast(dict[str, Any], _jobs()["check"])


def test_workflow_is_in_the_repository_root() -> None:
    assert WORKFLOW.is_file()
    assert not (HARNESS_DIR / ".github" / "workflows").exists()


def test_steps_run_in_the_harness_folder() -> None:
    assert _job()["defaults"]["run"]["working-directory"] == HARNESS_DIR.name


def test_workflow_runs_every_check() -> None:
    commands = [step.get("run", "") for step in _job()["steps"]]
    for command in (
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run pyright",
        "uv run pytest",
    ):
        assert command in commands


def test_workflow_runs_for_pull_requests() -> None:
    workflow = cast(dict[object, Any], yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    # PyYAML (YAML 1.1) reads the bare `on` key as the boolean True.
    assert "pull_request" in workflow[True]


def test_a_pull_request_branch_runs_the_checks_once() -> None:
    """PBH-73: a push to a branch with a pull request must not start a second run."""
    workflow = cast(dict[object, Any], yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    assert workflow[True]["push"] == {"branches": ["main"]}


def test_actions_do_not_run_on_a_deprecated_node_version() -> None:
    """PBH-73: the first major version of each action that runs on Node.js 24."""
    first_node24 = {"actions/checkout": 5, "astral-sh/setup-uv": 7}
    used = [
        step["uses"].split("@")
        for job in _jobs().values()
        for step in job["steps"]
        if "uses" in step
    ]
    assert {action for action, _ in used} <= first_node24.keys(), "add the new action to this test"
    for action, version in used:
        assert int(version.removeprefix("v").split(".")[0]) >= first_node24[action], action


def test_the_tests_also_run_on_windows() -> None:
    job = _jobs()["check-windows"]
    assert job["runs-on"] == "windows-latest"
    assert job["defaults"]["run"]["working-directory"] == HARNESS_DIR.name
    assert any(step.get("run", "").startswith("uv run pytest") for step in job["steps"])
