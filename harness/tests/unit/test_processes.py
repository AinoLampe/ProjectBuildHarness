"""PBH-55: nothing a command started keeps running after it."""

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path

import pytest

from harness import processes
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.core.errors import AgentCallFailed
from harness.processes import ProcessStopped, allow_again, run_process, stop_all, stop_on_signals
from harness.sandbox import Sandbox
from tests.fakes.docker import linux_docker
from tests.fakes.launcher import python_launcher


@pytest.fixture(autouse=True)
def _commands_allowed_again() -> Generator[None]:  # pyright: ignore[reportUnusedFunction]
    """A test that fails after a stop must not fail the ones after it."""
    yield
    allow_again()


def _kill_self(number: int) -> None:
    """Deliver a signal to this process. `os.kill` on Windows would end it."""
    if sys.platform == "win32":
        signal.raise_signal(number)
    else:
        os.kill(os.getpid(), number)


# starts a child that would write `late` after a moment, then hangs
HANGS = """import subprocess, sys, time
subprocess.Popen([sys.executable, "-c",
    "import pathlib, time; time.sleep(3); pathlib.Path('late').write_text('x')"],
    start_new_session=DETACH)
print("started", flush=True)
time.sleep(60)
"""

# the parent of the writer exits at once: no descendant of the command is left
WRITER = "import pathlib, time; time.sleep(3); pathlib.Path('late').write_text('x')"
STARTER = """import subprocess, sys
subprocess.Popen([sys.executable, "-c", WRITER], start_new_session=True,
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""
ORPHANS = """import subprocess, sys, time
subprocess.run([sys.executable, "starter.py"], check=True)
print("orphaned", flush=True)
time.sleep(60)
"""
# long enough to start Python twice on a loaded Windows runner
TIMEOUT_S = 2.0


def _script(tmp_path: Path, code: str) -> list[str]:
    script = tmp_path / "hangs.py"
    script.write_text(code, encoding="utf-8")
    return [sys.executable, str(script)]


def _hanging(tmp_path: Path, *, detach: bool = False) -> list[str]:
    return _script(tmp_path, HANGS.replace("DETACH", str(detach)))


def _no_late_write(tmp_path: Path) -> None:
    time.sleep(3.5)
    assert not (tmp_path / "late").exists()


@pytest.mark.parametrize("detach", [False, True])
def test_a_timeout_ends_the_processes_the_command_started(tmp_path: Path, detach: bool) -> None:
    if detach and not (Path("/proc").is_dir() or sys.platform == "win32"):
        pytest.skip("a detached child is only found on Linux and Windows")

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_process(_hanging(tmp_path, detach=detach), timeout=TIMEOUT_S, cwd=tmp_path)

    assert "started" in str(raised.value.output)
    _no_late_write(tmp_path)


@pytest.mark.skipif(
    not (Path("/proc").is_dir() or sys.platform == "win32"),
    reason="orphans are only found on Linux and Windows",
)
def test_a_timeout_also_ends_an_orphaned_daemon(tmp_path: Path) -> None:
    starter = STARTER.replace("WRITER", repr(WRITER))
    (tmp_path / "starter.py").write_text(starter, encoding="utf-8")

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_process(_script(tmp_path, ORPHANS), timeout=TIMEOUT_S, cwd=tmp_path)

    assert "orphaned" in str(raised.value.output)
    _no_late_write(tmp_path)


def test_stop_all_ends_running_commands_and_refuses_new_ones(tmp_path: Path) -> None:
    timer = threading.Timer(TIMEOUT_S, stop_all)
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


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "terminate"])
def test_a_termination_signal_stops_the_commands(tmp_path: Path, number: int) -> None:
    timer = threading.Timer(TIMEOUT_S, _kill_self, (number,))
    previous = signal.getsignal(number)
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt), stop_on_signals():
        timer.start()
        run_process(_hanging(tmp_path), timeout=60, cwd=tmp_path)
    assert time.monotonic() - started < 30  # not only when the command's time was up
    assert signal.getsignal(number) == previous
    assert not processes._running  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ProcessStopped):
        run_process([sys.executable, "-c", ""], timeout=60)
    allow_again()
    _no_late_write(tmp_path)


def test_a_signal_during_the_start_of_a_command_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = subprocess.Popen
    sent: list[int] = []

    def interrupted(*args: object, **kwargs: object) -> "subprocess.Popen[str]":
        process = start(*args, **kwargs)  # type: ignore[call-overload]
        if not sent:  # not again for the `taskkill` that ends it on Windows
            sent.append(signal.SIGINT)
            _kill_self(signal.SIGINT)
        return process  # pyright: ignore[reportUnknownVariableType]

    command = _hanging(tmp_path)
    monkeypatch.setattr(processes.subprocess, "Popen", interrupted)
    with pytest.raises(KeyboardInterrupt), stop_on_signals():
        run_process(command, timeout=60, cwd=tmp_path)
    allow_again()
    _no_late_write(tmp_path)


def test_a_claude_call_that_times_out_can_be_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in = python_launcher(tmp_path / "bin", "claude", HANGS.replace("DETACH", "False"))
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path, implement_model="m", review_model="r", command_timeout_s=TIMEOUT_S
    )

    with pytest.raises(AgentCallFailed, match="timed out"):
        adapter.run(tmp_path, "prompt", Sandbox(root=tmp_path))

    _no_late_write(tmp_path)


def _docker_is_up() -> bool:
    if not linux_docker():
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
