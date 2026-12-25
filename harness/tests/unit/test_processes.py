"""PBH-55: nothing a command started keeps running after it."""

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from harness import processes
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.core.errors import AgentCallFailed
from harness.processes import ProcessStopped, allow_again, run_process, stop_all, stop_on_signals
from harness.sandbox import Sandbox

posix = pytest.mark.skipif(os.name == "nt", reason="uses a shell script and process groups")

# starts a child that would write `late` after a moment, then hangs
HANGS = """import subprocess, sys, time
subprocess.Popen([sys.executable, "-c",
    "import pathlib, time; time.sleep(1.5); pathlib.Path('late').write_text('x')"],
    start_new_session=DETACH)
print("started", flush=True)
time.sleep(60)
"""


def _hanging(tmp_path: Path, *, detach: bool = False) -> list[str]:
    script = tmp_path / "hangs.py"
    script.write_text(HANGS.replace("DETACH", str(detach)), encoding="utf-8")
    return [sys.executable, str(script)]


def _no_late_write(tmp_path: Path) -> None:
    time.sleep(2.0)
    assert not (tmp_path / "late").exists()


@posix
@pytest.mark.parametrize("detach", [False, True])
def test_a_timeout_ends_the_processes_the_command_started(tmp_path: Path, detach: bool) -> None:
    if detach and not Path("/proc").is_dir():
        pytest.skip("a detached child is only found on Linux")

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_process(_hanging(tmp_path, detach=detach), timeout=0.7, cwd=tmp_path)

    assert "started" in str(raised.value.output)
    _no_late_write(tmp_path)


@posix
@pytest.mark.skipif(not Path("/proc").is_dir(), reason="orphans are only found on Linux")
def test_a_timeout_also_ends_an_orphaned_daemon(tmp_path: Path) -> None:
    # the parent of the writer exits at once: no descendant of the command is left
    command = (
        "setsid sh -c '(sleep 1.5; echo x > late) > /dev/null 2>&1 &' "
        "< /dev/null > /dev/null 2>&1; sleep 60"
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_process(["sh", "-c", command], timeout=0.7, cwd=tmp_path)

    _no_late_write(tmp_path)


@posix
def test_stop_all_ends_running_commands_and_refuses_new_ones(tmp_path: Path) -> None:
    timer = threading.Timer(0.7, stop_all)
    timer.start()
    try:
        with pytest.raises(ProcessStopped):
            run_process(_hanging(tmp_path), timeout=60, cwd=tmp_path)
        with pytest.raises(ProcessStopped):
            run_process([sys.executable, "-c", ""], timeout=60)
    finally:
        timer.join()
        allow_again()
    _no_late_write(tmp_path)
    assert run_process([sys.executable, "-c", "print(1)"], timeout=60).stdout == "1\n"


@posix
def test_a_termination_signal_stops_the_commands(tmp_path: Path) -> None:
    timer = threading.Timer(0.7, os.kill, (os.getpid(), signal.SIGTERM))
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(KeyboardInterrupt), stop_on_signals():
        timer.start()
        run_process(_hanging(tmp_path), timeout=60, cwd=tmp_path)
    assert signal.getsignal(signal.SIGTERM) == previous
    assert not processes._running  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ProcessStopped):
        run_process([sys.executable, "-c", ""], timeout=60)
    allow_again()
    _no_late_write(tmp_path)


@posix
def test_a_signal_during_the_start_of_a_command_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = subprocess.Popen

    def interrupted(*args: object, **kwargs: object) -> "subprocess.Popen[str]":
        process = start(*args, **kwargs)  # type: ignore[call-overload]
        os.kill(os.getpid(), signal.SIGINT)
        return process  # pyright: ignore[reportUnknownVariableType]

    command = _hanging(tmp_path)
    monkeypatch.setattr(processes.subprocess, "Popen", interrupted)
    with pytest.raises(KeyboardInterrupt), stop_on_signals():
        run_process(command, timeout=60, cwd=tmp_path)
    allow_again()
    _no_late_write(tmp_path)


@posix
def test_a_claude_call_that_times_out_can_be_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = tmp_path / "bin" / "claude"
    stand_in.parent.mkdir()
    stand_in.write_text("#!/bin/sh\n(sleep 1.5; echo x > late) &\nsleep 60\n", encoding="utf-8")
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path, implement_model="m", review_model="r", command_timeout_s=0.7
    )

    with pytest.raises(AgentCallFailed, match="timed out"):
        adapter.run(tmp_path, "prompt", Sandbox(root=tmp_path))

    _no_late_write(tmp_path)


def _docker_is_up() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(["docker", "info"], capture_output=True, check=False)
    image = subprocess.run(
        ["docker", "image", "inspect", "alpine:latest"], capture_output=True, check=False
    )
    return info.returncode == 0 and image.returncode == 0


@pytest.mark.skipif(not _docker_is_up(), reason="needs Docker with the alpine image")
def test_a_timeout_removes_the_container(tmp_path: Path) -> None:
    box = Sandbox(root=tmp_path, container_image="alpine:latest", default_timeout_s=3.0)

    result = box.run(["sh", "-c", "sleep 8; echo x > late"])

    assert result.exit_code == 124 and "timed out" in result.stderr
    left = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "name=harness-"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert left.stdout.strip() == ""
    time.sleep(7.0)
    assert not (tmp_path / "late").exists()
