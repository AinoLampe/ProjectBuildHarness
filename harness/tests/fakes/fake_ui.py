"""`harness ui` whose runs use the fake worker (PBH-32)."""

import sys
from collections.abc import Callable
from pathlib import Path

import typer
from typer.testing import CliRunner

from harness import worker_client
from harness.cli import app


def command(project: Path, from_stage: str | None = None) -> list[str]:
    started = [sys.executable, "-m", "tests.fakes.fake_worker", "--project", str(project)]
    return [*started, "--from", from_stage] if from_stage else started


if __name__ == "__main__":
    worker_client.worker_command = command
    app()


def drive[T](call: Callable[[], T], *, input_text: str) -> T:
    """Run a prompt-using function inside a throwaway typer app with `input_text`
    as the terminal input."""
    wrapper = typer.Typer()
    results: list[T] = []

    def go() -> None:
        results.append(call())

    wrapper.command()(go)

    outcome = CliRunner().invoke(wrapper, [], input=input_text)
    assert outcome.exit_code == 0, outcome.output
    return results[0]
