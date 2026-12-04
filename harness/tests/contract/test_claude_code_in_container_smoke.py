"""Gated smoke test (T-740): a trivial `inspect()` run inside the real
container. Skipped unless Docker, the sandbox image and a `claude` binary
inside it are all available — plus an API key to hand through."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.sandbox import Sandbox

IMAGE = "harness/devcontainer:latest"


def _claude_in_image() -> bool:
    if shutil.which("docker") is None or not os.environ.get("ANTHROPIC_API_KEY"):
        return False
    try:
        probe = subprocess.run(  # noqa: S603 -- fixed argv
            ["docker", "run", "--rm", IMAGE, "claude", "--version"],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(
    not _claude_in_image(),
    reason="requires Docker, the harness/devcontainer image with `claude`, and ANTHROPIC_API_KEY",
)


def test_inspect_runs_inside_the_container(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hi", encoding="utf-8")
    sandbox = Sandbox(root=tmp_path, container_image=IMAGE)
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path,
        implement_model="claude-sonnet-4-6",
        review_model="claude-sonnet-4-6",
        sandbox=sandbox,
        agent_in_container=True,
    )
    result = adapter.inspect("Reply with the single word OK.")
    assert result.success is True
