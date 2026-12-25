"""PBH-62: reviewer and survey can only read, whatever the settings allow."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from harness.adapters.claude_code import ClaudeCodeAdapter


def _option(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


@pytest.mark.parametrize("call", ["inspect", "review"])
def test_reviewer_and_survey_are_limited_to_reading_tools(tmp_path: Path, call: str) -> None:
    commands: list[list[str]] = []

    def runner(command: list[str], cwd: Path, _stdin: str) -> "subprocess.CompletedProcess[str]":
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout='{"result": "ok"}', stderr="")

    adapter = ClaudeCodeAdapter(
        project_root=tmp_path, implement_model="m", review_model="r", process_runner=runner
    )
    if call == "inspect":
        adapter.inspect("survey")
    else:
        adapter.review("T-1", [], "criteria", "results", "prompt")

    command = commands[0]
    assert _option(command, "--tools") == "Read,Glob,Grep"  # limits, not only permits
    assert _option(command, "--setting-sources") == ""
    assert "--strict-mcp-config" in command and "--mcp-config" not in command


@pytest.mark.skipif(
    not os.environ.get("HARNESS_REAL_CLAUDE") or shutil.which("claude") is None,
    reason="makes a real model call; set HARNESS_REAL_CLAUDE=1",
)
def test_a_real_reviewer_cannot_write_despite_permissive_settings(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        '{"permissions": {"allow": ["Write(*)", "Edit(*)", "Bash(*)"]}}', encoding="utf-8"
    )
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path, implement_model="haiku", review_model="haiku"
    )

    adapter.inspect("Create the file proof.txt containing x.")

    assert not (tmp_path / "proof.txt").exists()
