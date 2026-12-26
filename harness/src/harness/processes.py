"""Run external commands so that nothing keeps running after them (PBH-55).

`subprocess.run(timeout=...)` ends only the direct child: what `claude` or a
test started keeps changing files, and a container survives its `docker run`.
`run_process` ends the whole process tree and removes the container, on a
timeout, on an interruption and when `stop_all()` is called, which is also
what stopping a whole run needs.
"""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path
from types import FrameType

if sys.platform == "win32":
    from harness.windows_job import CREATE_SUSPENDED, Job

_KILL_WAIT_S = 10.0
# Windows cannot interrupt a wait: a signal is handled between two slices
_WAIT_SLICE_S = 0.5
# set in the environment of every command: whatever it starts inherits it
_CALL_MARKER = "HARNESS_CALL_ID"


class ProcessStopped(OSError):  # noqa: N818 -- it was stopped, nothing failed
    """`stop_all()` ended the command, or forbids starting one."""


class _Running:
    def __init__(
        self, process: "subprocess.Popen[str]", container: str | None, call_id: str
    ) -> None:
        self.process = process
        self.container = container
        self.call_id = call_id
        self.stopped = False
        if sys.platform == "win32":
            try:
                self.job = Job(process)  # also lets the suspended process run
            except BaseException:
                process.kill()  # it would stay suspended
                raise

    def kill(self) -> None:
        if sys.platform == "win32":
            with _lock:  # not while the handle is being closed
                self.job.terminate()
        _kill_tree(self.process, self.call_id)
        if self.container is not None:
            _remove_container(self.container)


# reentrant: the signal handler runs on the main thread, which may hold it
_lock = threading.RLock()
_running: set[_Running] = set()
_stopping = threading.Event()


class _MainThread:
    """A signal that arrives while a process is being started waits until the
    process is registered, or it would not be ended."""

    spawning = False
    signalled = False


@contextlib.contextmanager
def _signal_deferred() -> Generator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _MainThread.spawning = True
    try:
        yield
    finally:
        _MainThread.spawning = False
        if _MainThread.signalled:
            _MainThread.signalled = False
            stop_all()
            raise KeyboardInterrupt


def _descendants(pid: int) -> list[int]:
    """Children of children, also those that left the process group (Linux)."""
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = entry.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1]
            children.setdefault(int(fields.split()[1]), []).append(int(entry.parent.name))
        except (OSError, IndexError, ValueError):
            continue
    found: list[int] = []
    queue = [pid]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


def _marked(call_id: str) -> list[int]:
    """Processes that carry the call's marker: also those that were orphaned
    by a double fork and so are no descendants any more (Linux)."""
    wanted = f"{_CALL_MARKER}={call_id}".encode()
    found: list[int] = []
    for entry in Path("/proc").glob("[0-9]*/environ"):
        try:
            if wanted in entry.read_bytes().split(b"\0"):
                found.append(int(entry.parent.name))
        except (OSError, ValueError):
            continue  # another user's process, or it has just ended
    return found


def _kill_tree(process: "subprocess.Popen[str]", call_id: str) -> None:
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603, S607 -- fixed argv
            ["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False
        )
    else:
        # read before their parents are gone
        others = {*_descendants(process.pid), *_marked(call_id)}
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        for pid in others:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
    process.kill()


def _remove_container(name: str) -> None:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(  # noqa: S603, S607 -- fixed argv
            ["docker", "rm", "-f", name], capture_output=True, check=False, timeout=60
        )


def resolved(argv: Sequence[str]) -> list[str]:
    """Windows only finds `.exe` files by name; `claude` installed by npm is
    `claude.cmd` (PBH-61). A launcher in the current directory, which may be
    the project, is not used, and a batch file gets no argument that `cmd.exe`
    would interpret."""
    command = list(argv)
    if sys.platform != "win32":
        return command
    found = shutil.which(command[0])
    if found is None:
        return command
    if Path(found).parent.resolve() == Path.cwd().resolve() and Path(command[0]).parent == Path():
        raise OSError(f"refusing to run {found} from the current directory")
    if found.lower().endswith((".cmd", ".bat")):
        for argument in command[1:]:
            if _unsafe_for_cmd(argument):
                raise OSError(f"{found} cannot safely be given the argument {argument!r}")
    command[0] = found
    return command


def _unsafe_for_cmd(argument: str) -> bool:
    """`%VAR%` expands even in quotes; the other characters act in an argument
    that is passed unquoted, that is, one without white space."""
    if any(c in argument for c in '%"\r\n'):
        return True
    quoted = " " in argument or "\t" in argument
    return not quoted and any(c in argument for c in "&|<>^")


def _named(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """A `docker run` gets a name, so that its container can be removed."""
    command = list(argv)
    if command[:2] != ["docker", "run"]:
        return command, None
    name = f"harness-{uuid.uuid4().hex[:16]}"
    return [*command[:2], f"--name={name}", *command[2:]], name


def _finish(running: _Running) -> tuple[str, str]:
    """What the killed command had written."""
    try:
        return running.process.communicate(timeout=_KILL_WAIT_S)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return "", ""


def _communicate(
    process: "subprocess.Popen[str]",
    input: str | None,
    timeout: float,  # noqa: A002
) -> tuple[str, str]:
    """`process.communicate`, which on Windows would not let a Ctrl-C through
    until the command ends."""
    if sys.platform != "win32":
        return process.communicate(input, timeout=timeout)
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        try:
            return process.communicate(input, timeout=max(0.0, min(left, _WAIT_SLICE_S)))
        except subprocess.TimeoutExpired:
            if left <= _WAIT_SLICE_S:
                raise subprocess.TimeoutExpired(process.args, timeout) from None
        input = None  # already on its way; a repeated call must not send it


def run_process(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    input: str | None = None,  # noqa: A002 -- the name `subprocess.run` uses
    env: Mapping[str, str] | None = None,
) -> "subprocess.CompletedProcess[str]":
    """Like `subprocess.run` with captured text output. Raises
    `subprocess.TimeoutExpired` after `timeout` seconds and `ProcessStopped`
    when the run is being stopped; either way nothing of it is left."""
    command, container = _named(argv)
    call_id = uuid.uuid4().hex
    environment = {**(os.environ if env is None else env), _CALL_MARKER: call_id}
    running: _Running | None = None
    try:
        with _signal_deferred(), _lock:
            if _stopping.is_set():
                raise ProcessStopped("the run is being stopped")
            process = subprocess.Popen(  # noqa: S603 -- argv is built, never a shell string
                resolved(command),
                cwd=cwd,
                env=environment,
                stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                # its own process group, so that the whole tree can be ended
                start_new_session=sys.platform != "win32",
                creationflags=CREATE_SUSPENDED if sys.platform == "win32" else 0,
            )
            running = _Running(process, container, call_id)
            _running.add(running)
        try:
            stdout, stderr = _communicate(running.process, input, timeout)
        except BaseException as exc:
            running.kill()
            out, err = _finish(running)
            if container is not None:
                _remove_container(container)  # it may have been created meanwhile
            if isinstance(exc, subprocess.TimeoutExpired):
                raise subprocess.TimeoutExpired(command, exc.timeout, out, err) from exc
            raise
        if running.stopped:
            raise ProcessStopped("the command was stopped")
        return subprocess.CompletedProcess(command, running.process.returncode, stdout, stderr)
    finally:
        if running is not None:
            with _lock:
                _running.discard(running)
                if sys.platform == "win32":
                    running.job.close()


def stop_all() -> None:
    """End every running command and refuse new ones until `allow_again()`."""
    with _lock:
        _stopping.set()
        running = list(_running)
        for item in running:
            item.stopped = True
    for item in running:
        item.kill()


def allow_again() -> None:
    _stopping.clear()


@contextlib.contextmanager
def stop_on_signals() -> Generator[None]:
    """Ctrl-C, SIGTERM and a closed terminal end the commands too: they run in
    their own process groups and would not get the signal, also not those of
    parallel sessions. After a signal nothing new is started."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    allow_again()

    def handle(_signum: int, _frame: FrameType | None) -> None:
        if _MainThread.spawning:
            _MainThread.signalled = True
            return
        stop_all()
        raise KeyboardInterrupt

    names = ("SIGINT", "SIGTERM", "SIGHUP")  # Windows has no SIGHUP
    numbers = [getattr(signal, n) for n in names if hasattr(signal, n)]
    previous = {
        number: signal.signal(number, handle)
        for number in numbers
        if signal.getsignal(number) != signal.SIG_IGN  # e.g. under nohup
    }
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
