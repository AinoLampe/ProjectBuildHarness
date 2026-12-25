"""PBH-49: long prompts reach `claude` on standard input."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.sandbox import CommandResult, Sandbox
from harness.stages.review import MAX_CHECK_OUTPUT_CHARS, clip_output, run_objective_checks
from tests.fakes.fake_parallel import RootSandbox

STAND_IN = """#!{python}
import json, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
    "result": f"{{len(prompt)}} {{prompt[-3:]}} {{len(' '.join(sys.argv))}}",
    "total_cost_usd": 0.0, "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
"""


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script with a shebang line")
def test_a_prompt_of_more_than_200_000_characters_reaches_a_real_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = tmp_path / "bin" / "claude"
    stand_in.parent.mkdir()
    stand_in.write_text(STAND_IN.format(python=sys.executable), encoding="utf-8")
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")
    adapter = ClaudeCodeAdapter(project_root=tmp_path, implement_model="m", review_model="r")
    prompt = "ä" * 250_000 + "end"

    for result in (adapter.run(tmp_path, prompt, Sandbox(root=tmp_path)), adapter.inspect(prompt)):
        length, tail, argv_length = result.summary.split()
        assert (int(length), tail) == (250_003, "end")
        assert int(argv_length) < 2_000


def test_the_container_keeps_standard_input_open(tmp_path: Path) -> None:
    calls: list[tuple[list[str], str]] = []

    def runner(command: list[str], cwd: Path, stdin: str) -> "subprocess.CompletedProcess[str]":
        calls.append((command, stdin))
        raise OSError("stop here")

    box = Sandbox(root=tmp_path)
    adapter = ClaudeCodeAdapter(
        project_root=box.root,
        implement_model="m",
        review_model="r",
        process_runner=runner,
        sandbox=box,
        agent_in_container=True,
    )

    with pytest.raises(Exception, match="stop here"):
        adapter.inspect("the prompt")

    command, stdin = calls[0]
    assert command[:3] == ["docker", "run", "-i"]
    assert stdin == "the prompt" and "the prompt" not in command


def test_long_check_output_keeps_its_end(tmp_path: Path) -> None:
    text = "x" * MAX_CHECK_OUTPUT_CHARS + "the summary"

    clipped = clip_output(text)

    assert clipped.endswith("the summary") and "11 characters of output cut" in clipped
    assert clip_output("short") == "short"
    noisy = clip_output("s" * 30_000 + "FAILED test_y", "e" * 50_000)
    assert "FAILED test_y" in noisy and noisy.endswith("e" * 100)
    assert len(noisy) < MAX_CHECK_OUTPUT_CHARS + 200

    class Loud(RootSandbox):
        def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
            return CommandResult(exit_code=1, stdout="y" * 100_000 + "FAILED test_x", stderr="")

    result = run_objective_checks(Loud(tmp_path), [])

    assert len(result.output) < 4 * (MAX_CHECK_OUTPUT_CHARS + 200)
    assert result.output.count("FAILED test_x") == 4
    assert all(len(d) <= MAX_CHECK_OUTPUT_CHARS + 100 for d in result.details.values())
