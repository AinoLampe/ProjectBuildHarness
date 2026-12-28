"""The UI server's side of a worker (PBH-31)."""

import contextlib
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

# longer than the worker's own grace period, so that it can clean up itself
_STOP_WAIT_S = 30.0

Message = dict[str, Any]


def worker_command(project: Path, from_stage: str | None = None) -> list[str]:
    command = [sys.executable, "-m", "harness.worker", "--project", str(project)]
    return [*command, "--from", from_stage] if from_stage else command


class Worker:
    """One run. `on_message` is called, on a thread of its own, with every
    message of the worker; the last one is its `result`, also when the
    process dies without sending one."""

    def __init__(self, command: Sequence[str], on_message: Callable[[Message], None]) -> None:
        self._on_message = on_message
        self._write_lock = threading.Lock()
        self._process = subprocess.Popen(  # noqa: S603 -- our own interpreter
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # its own group: Ctrl-C in the terminal reaches the server, which stops it
            start_new_session=sys.platform != "win32",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    @property
    def running(self) -> bool:
        return self._reader.is_alive()

    def _read(self) -> None:
        output = self._process.stdout
        assert output is not None
        finished = False
        for line in output:
            try:
                message = cast("Message", json.loads(line))
            except ValueError:
                continue
            finished = finished or message.get("type") == "result"
            self._on_message(message)
        code = self._process.wait()
        if not finished:
            self._on_message(
                {
                    "type": "result",
                    "kind": "unexpected_error",
                    "messages": [f"the run process ended without a result (exit code {code})"],
                    "completed_stages": [],
                }
            )

    def send(self, message: Message) -> None:
        stream = self._process.stdin
        assert stream is not None
        with self._write_lock, contextlib.suppress(OSError, ValueError):  # it has ended
            stream.write((json.dumps(message) + "\n").encode("utf-8"))
            stream.flush()

    def stop(self) -> None:
        """Stop the run and wait until the process and its commands are gone."""
        self.send({"type": "stop"})
        try:
            self._process.wait(timeout=_STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._reader.join(timeout=_STOP_WAIT_S)

    def disconnect(self) -> None:
        """Close the pipe to it, as when this process dies."""
        stream = self._process.stdin
        assert stream is not None
        with contextlib.suppress(OSError):
            stream.close()

    def wait(self, timeout: float) -> int:
        code = self._process.wait(timeout=timeout)
        self._reader.join(timeout=timeout)
        return code
