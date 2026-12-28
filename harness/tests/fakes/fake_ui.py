"""`harness ui` whose runs use the fake worker (PBH-32)."""

import sys
from pathlib import Path

from harness import worker_client
from harness.cli import app


def command(project: Path, from_stage: str | None = None) -> list[str]:
    started = [sys.executable, "-m", "tests.fakes.fake_worker", "--project", str(project)]
    return [*started, "--from", from_stage] if from_stage else started


if __name__ == "__main__":
    worker_client.worker_command = command
    app()
