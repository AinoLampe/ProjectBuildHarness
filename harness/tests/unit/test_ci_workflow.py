"""PBH-39: GitHub only reads workflows from `.github/workflows/` in the repository
root, so the CI workflow has to live there and run its steps inside `harness/`."""

from pathlib import Path
from typing import Any, cast

import yaml

HARNESS_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = HARNESS_DIR.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _job() -> dict[str, Any]:
    workflow = cast(dict[str, Any], yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    return cast(dict[str, Any], workflow["jobs"]["check"])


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
