"""The run the UI server has started, as the page shows it (PBH-32).

One worker process at a time. Its messages are kept here; the page asks for
the current state at short intervals.
"""

import contextlib
import threading
import time
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from harness.core.errors import HarnessError
from harness.lock import ProjectBusy, active_run, project_lock
from harness.worker_client import Worker

Message = dict[str, Any]
Command = Callable[[Path, str | None], Sequence[str]]

_KEPT_NOTES = 200
# a worker that was just started does not hold the lock yet
_WAITING = {"interview": "Waiting for your answers", "approval": "Waiting for your approval"}


class Locked(HarnessError):  # reads as what happened
    """Settings and input files are read-only while a run is active."""


class RunRefused(HarnessError):  # reads as what happened
    """The request does not fit the state of the run."""


class RunManager:
    def __init__(self, project: Path, command: Command) -> None:
        self.project = project
        self._command = command
        self._lock = threading.RLock()
        self._worker: Worker | None = None
        self._number = 0  # messages of an earlier worker are ignored
        self._reset()

    def _reset(self) -> None:
        self.stopping = False
        self.stage: str | None = None
        self.activity = ""
        self.since = time.time()
        self.notes: list[dict[str, str]] = []
        self.request: Message | None = None
        self.request_error: str | None = None
        self.answered: Message | None = None
        self.result: Message | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._worker is not None and self.result is None

    @contextlib.contextmanager
    def unlocked(self) -> Generator[None]:
        """Held while something a run reads is written, so none starts meanwhile."""
        reason = "a run is active; settings and input files can be changed when it has ended"
        if self.running:
            raise Locked(reason)
        try:
            with project_lock(self.project, "harness ui, saving"):
                yield
        except ProjectBusy as busy:
            raise Locked(f"{reason} ({busy})") from busy

    def holder(self) -> str | None:
        """Who holds the project: this server's run, or one in a terminal."""
        if self.running:
            return "harness ui"
        return active_run(self.project)

    def start(self, from_stage: str | None) -> None:
        with self._lock:
            if self.running:
                raise RunRefused("a run is active already")
            if holder := active_run(self.project):
                raise RunRefused(f"another run is working on this project ({holder})")
            self._worker = None  # should the start fail, no run is active
            self._reset()
            self._number += 1
            number = self._number
            self.activity = "Starting"
            self._worker = Worker(
                self._command(self.project, from_stage),
                lambda message: self._take(number, message),
            )

    def stop(self) -> None:
        with self._lock:
            worker = self._worker
            if worker is None or not self.running:
                raise RunRefused("no run is active here")
            self.stopping = True
            self.request = None
            self._doing("Stopping")
        worker.send({"type": "stop"})

    def shutdown(self) -> bool:
        """Stop the run and wait for its processes; whether there was one."""
        worker = self._worker
        if worker is None or not self.running:
            return False
        worker.stop()
        return True

    def open_request(self, request_id: str) -> Message:
        with self._lock:
            if self.request is None or self.request["id"] != request_id:
                raise RunRefused(
                    "this has been answered already, or the run has moved on; "
                    "the page shows the current state"
                )
            return self.request

    def reply(self, request_id: str, message_type: str, fields: Message) -> None:
        """Answer the open request. Only the first answer counts."""
        with self._lock:
            request, worker = self.open_request(request_id), self._worker
            assert worker is not None  # there is a request only from a worker
            expected = "answers" if request["type"] == "interview" else "decision"
            if message_type != expected:
                raise RunRefused("the run is waiting for something else")
            self.answered, self.request, self.request_error = request, None, None
            self._doing("Claude is working on the next step")
        worker.send({**fields, "type": message_type, "id": request_id})

    def _doing(self, activity: str) -> None:
        self.activity, self.since = activity, time.time()

    def _take(self, number: int, message: Message) -> None:
        with self._lock:
            if number != self._number:
                return
            match message.get("type"):
                case "stage":
                    if message.get("event") == "start":
                        self.stage = str(message.get("stage"))
                        self._doing(f"Working on: {self.stage}")
                case "notice" | "warning" as kind:
                    self.notes.append({"kind": kind, "text": str(message.get("text"))})
                    del self.notes[:-_KEPT_NOTES]
                case "interview" | "approval" as kind:
                    self.request, self.request_error = message, None
                    self._doing(_WAITING[kind])
                case "rejected":
                    if self.answered and message.get("id") == self.answered["id"]:
                        self.request, self.answered = self.answered, None
                        self.request_error = str(message.get("reason"))
                        self._doing(_WAITING[self.request["type"]])
                case "result":
                    # tells one ending from the next, for the notification
                    if self.stopping and message.get("kind") == "unexpected_error":
                        # it had to be ended without a result: still a stop
                        message = {"type": "result", "kind": "stopped", "messages": []}
                    # the stage it ended in decides what can be done now
                    ended = {**message, "id": uuid4().hex, "stage": self.stage}
                    self.result, self.request = ended, None
                    self.stopping = False
                    self._doing("")
                case _:
                    pass

    def snapshot(self) -> Message:
        with self._lock:
            running = self.running
            return {
                "running": running,
                "stopping": running and self.stopping,
                "stage": self.stage if running else None,
                "activity": self.activity,
                "seconds": int(time.time() - self.since) if running else 0,
                "notes": list(self.notes),
                "request": self.request,
                "request_error": self.request_error,
                "result": self.result,
            }
