"""A run in its own process, for the UI (PBH-31).

It does what `harness run` does and talks JSON, one object per line, over its
standard input and output. It sends `stage`, `notice`, `warning`,
`interview`, `approval`, `rejected` and finally `result`; it takes `answers`,
`decision` and `stop`. When the input ends, the other side is gone, and the
run stops as for `stop`, with every process it started.
"""

import argparse
import json
import os
import queue
import signal
import sys
import threading
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import typer

from harness import cli
from harness.config import load_config
from harness.contracts import InterviewAnswers, InterviewRound
from harness.core.clock import SystemClock, archive_stamp
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest, GateResponse
from harness.lock import LockFailed, ProjectBusy, project_lock
from harness.orchestrator import OrchestratorResult
from harness.outcome import RunOutcome, execute, outcome_of_error
from harness.processes import stop_all, stop_on_signals
from harness.protected import check_interrupted
from harness.redact import redact
from harness.stages.concept import answers_problem
from harness.workspace import ProjectNotReady

# after a stop, a call that cannot be interrupted is not waited for longer
_GRACE_S = 20.0
_WAIT_SLICE_S = 0.2

Message = dict[str, Any]


class Channel:
    """The two pipes to the UI server."""

    def __init__(self, incoming: int, outgoing: int, on_stop: Callable[[], None]) -> None:
        self._incoming = incoming
        self._outgoing = outgoing
        self._on_stop = on_stop
        self._write_lock = threading.Lock()  # parallel sessions report too
        self._replies: queue.Queue[Message] = queue.Queue()
        self.stopped = False

    def start(self) -> None:
        threading.Thread(target=self._read, daemon=True).start()

    def send(self, message_type: str, /, **fields: Any) -> None:
        # reasons come from commands and libraries; a document stays as it is
        if message_type in ("warning", "notice", "rejected"):
            fields = {k: redact(v) if k in ("text", "reason") else v for k, v in fields.items()}
        elif message_type == "result":
            fields["messages"] = [redact(m) for m in fields["messages"]]
        data = (json.dumps({"type": message_type, **fields}) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                while data:
                    data = data[os.write(self._outgoing, data) :]
            except OSError:
                pass  # the other side is gone; the input ends and stops the run

    def _read(self) -> None:
        # not `sys.stdin`: its lock would be held by this thread at exit
        buffer = b""
        while True:
            try:
                chunk = os.read(self._incoming, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                break
            buffer += chunk
            *lines, buffer = buffer.split(b"\n")
            for line in lines:
                self._take(line)
        self.stop()

    def _take(self, line: bytes) -> None:
        try:
            message: object = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        parsed = cast("Message", message)
        if parsed.get("type") == "stop":
            self.stop()
        else:
            self._replies.put(parsed)

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            self._on_stop()

    def ask(
        self, kind: str, reply_kind: str, parse: Callable[[Message], Any], **fields: Any
    ) -> Any:
        """Send a request and wait, without a time limit, for the reply that
        names it. `parse` raises `ValueError` for one that cannot be used."""
        request_id = uuid.uuid4().hex
        self.send(kind, id=request_id, **fields)
        while True:
            if self.stopped:
                raise KeyboardInterrupt
            try:  # in slices: a stop must get through also on Windows
                reply = self._replies.get(timeout=_WAIT_SLICE_S)
            except queue.Empty:
                continue
            if reply.get("id") != request_id or reply.get("type") != reply_kind:
                self.send("rejected", id=reply.get("id"), reason="this request is no longer open")
                continue
            try:
                return parse(reply)
            except ValueError as exc:
                self.send("rejected", id=request_id, reason=str(exc))

    def ask_user(self, interview: InterviewRound) -> InterviewAnswers:
        def parse(reply: Message) -> InterviewAnswers:
            answers = InterviewAnswers.model_validate(reply.get("answers"))
            if problem := answers_problem(interview, answers):
                raise ValueError(problem)
            return answers

        return self.ask("interview", "answers", parse, round=interview.model_dump(mode="json"))

    def gate(self, request: ApprovalRequest) -> GateResponse:
        def parse(reply: Message) -> GateResponse:
            match reply.get("decision"):
                case "approve":
                    return GateResponse("approve")
                case "edit":
                    edited = reply.get("edited_artifact")
                    if not isinstance(edited, str) or not edited.strip():
                        raise ValueError("an edit needs the changed text")
                    return GateResponse("edit", edited_artifact=edited)
                case "reject":
                    feedback = reply.get("feedback")
                    if not isinstance(feedback, str) or not feedback.strip():
                        raise ValueError("a rejection needs feedback")
                    return GateResponse("reject", feedback=feedback)
                case other:
                    raise ValueError(f"unknown decision {other!r}")

        return self.ask("approval", "decision", parse, **approval_fields(request))


def approval_fields(request: ApprovalRequest) -> Message:
    return {
        "stage": request.stage,
        "path": str(request.path) if request.path is not None else None,
        "text": request.text,
        "second_attempt": request.second_attempt,
        "last_attempt": request.last_attempt,
        "feedback": request.feedback,
        "rejected_text": request.rejected_text,
        "change_reason": request.change_reason,
        "approved_before": request.approved_before,
        "replaced_edits": list(request.replaced_edits),
    }


def _run(project: Path, from_stage: str | None, channel: Channel) -> RunOutcome:
    """`harness run`, with the channel in place of the terminal."""
    folder = ProjectFolder(project)

    def warn(text: str) -> None:
        channel.send("warning", text=text)

    def pipeline() -> OrchestratorResult:
        config = load_config(folder.harness_config_yaml, on_warning=warn)
        cli.preflight_backend(config)
        cli.preflight_sandbox(folder, config)
        cli.preflight_effort(folder, config)
        try:
            cli.preflight_parallel(folder, config)
        except ProjectNotReady as problem:
            return OrchestratorResult(
                [], True, "setup_error", [str(problem)], problem="ProjectNotReady"
            )
        orchestrator = cli.build_orchestrator(folder, config, SystemClock())
        orchestrator.ask_user = channel.ask_user
        orchestrator.gate_io = channel.gate
        orchestrator.on_warning = warn
        orchestrator.on_notice = lambda text: channel.send("notice", text=text)
        orchestrator.on_stage = lambda stage, event: channel.send("stage", stage=stage, event=event)
        if from_stage is not None:
            orchestrator.invalidate_from(from_stage)
        return orchestrator.run()

    try:
        with project_lock(project, "harness ui"):
            stamp = archive_stamp(SystemClock().now())
            if changed := check_interrupted(project, stamp):
                return RunOutcome("files_changed", [changed])
            try:
                return execute(pipeline, passthrough=(typer.Exit,))
            except typer.Exit as exit_:  # a preflight; its reason is the cause
                return RunOutcome("preflight_failed", [str(exit_.__cause__)])
    except ProjectBusy as busy:
        return RunOutcome("project_busy", [str(busy)])
    except (LockFailed, OSError) as error:
        return outcome_of_error(error)


_running = threading.Event()


def _interrupt_main() -> None:
    """What Ctrl-C does in a terminal run: end the commands and unwind."""
    if not _running.is_set():
        return  # the run has ended; only its result is left to send
    stop_all()
    watchdog = threading.Timer(_GRACE_S, _give_up)
    watchdog.daemon = True
    watchdog.start()
    if sys.platform == "win32":
        signal.raise_signal(signal.SIGINT)
    else:  # also gets the main thread out of a blocking read
        main = threading.main_thread().ident
        assert main is not None
        signal.pthread_kill(main, signal.SIGINT)


def _give_up() -> None:
    stop_all()
    os._exit(130)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="harness-worker")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--from", dest="from_stage", default=None)
    args = parser.parse_args(argv)
    # started from a background shell job SIGINT is ignored, and a stop needs it
    signal.signal(signal.SIGINT, signal.default_int_handler)

    # the protocol gets its own descriptors: whatever else prints goes to stderr
    incoming = os.dup(0)
    outgoing = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.dup2(2, 1)

    channel = Channel(incoming, outgoing, _interrupt_main)
    outcome = RunOutcome("stopped")
    with stop_on_signals():
        try:
            _running.set()
            channel.start()
            outcome = _run(args.project, args.from_stage, channel)
        except KeyboardInterrupt:
            pass
        finally:
            _running.clear()
    if channel.stopped:
        outcome = RunOutcome("stopped", completed_stages=outcome.completed_stages)
    channel.send(
        "result",
        kind=outcome.kind,
        messages=outcome.messages,
        completed_stages=outcome.completed_stages,
    )


if __name__ == "__main__":
    main()
