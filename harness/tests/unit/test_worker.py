"""A run in its own process (PBH-31)."""

import json
import queue
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from harness.folder import ProjectFolder
from harness.journal import open_escalations, read_progress
from harness.lock import ProjectBusy, active_run, lock_path, project_lock
from harness.worker_client import Worker
from tests.test_e2e_pipeline import CONFIG_YAML
from tests.unit.test_parallel import make_project

ROOT = Path(__file__).parents[2]
WAIT_S = 60.0
INTERACTIVE = CONFIG_YAML.replace("concept: auto_approve", "concept: interactive")


class Run:
    def __init__(self, project: Path, from_stage: str | None = None) -> None:
        self.messages: list[dict[str, Any]] = []
        self.inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        command = [sys.executable, "-m", "tests.fakes.fake_worker", "--project", str(project)]
        command += ["--from", from_stage] if from_stage else []
        self.worker = Worker(command, self._take)

    def _take(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        self.inbox.put(message)

    def next(self, kind: str) -> dict[str, Any]:
        deadline = time.monotonic() + WAIT_S
        while True:
            message = self.inbox.get(timeout=max(0.1, deadline - time.monotonic()))
            if message["type"] == kind:
                return message
            assert message["type"] != "result", message

    def result(self) -> dict[str, Any]:
        message = self.next("result")
        self.worker.wait(WAIT_S)
        return message


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)  # so that the worker finds `tests`
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.delenv("FAKE_WORKER", raising=False)


def project(tmp_path: Path, config: str = CONFIG_YAML) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "harness.config.yaml").write_text(config, encoding="utf-8")
    (root / "requirements.md").write_text("build a project API", encoding="utf-8")
    return root


def answers(message: dict[str, Any]) -> dict[str, Any]:
    round_ = message["round"]
    items = [{"id": i["id"], "decision": "answer", "text": "JWT"} for i in round_["blocking"]]
    items += [{"id": i["id"], "decision": "accept"} for i in round_["assumptions"]]
    return {"type": "answers", "id": message["id"], "answers": {"items": items}}


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            status = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            return True
        if status.rsplit(")", 1)[1].split()[0] == "Z":
            return True
        time.sleep(0.05)
    return False


def sleeper(root: Path, name: str = "sleeper.pid") -> int:
    path = root.parent / name
    deadline = time.monotonic() + WAIT_S
    while not (path.is_file() and path.read_text()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    pid = int(path.read_text())
    path.unlink()
    return pid


def test_a_run_with_interview_and_approval_goes_through_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "interview")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    root = project(tmp_path, INTERACTIVE)
    run = Run(root)

    interview = run.next("interview")
    assert interview["round"]["blocking"][0]["id"] == "Q-1"
    # an outdated id and an answer the interview refuses change nothing
    run.worker.send({**answers(interview), "id": "old"})
    assert "no longer open" in run.next("rejected")["reason"]
    run.worker.send({"type": "answers", "id": interview["id"], "answers": {"items": []}})
    assert "no valid answer" in run.next("rejected")["reason"]
    run.worker.send(answers(interview))

    approval = run.next("approval")
    assert approval["stage"] == "concept"
    assert approval["text"].startswith("#")
    run.worker.send({"type": "decision", "id": approval["id"], "decision": "reject"})
    assert "feedback" in run.next("rejected")["reason"]
    run.worker.send({"type": "decision", "id": approval["id"], "decision": "approve"})
    run.worker.send({"type": "decision", "id": approval["id"], "decision": "approve"})

    result = run.result()
    assert result["kind"] == "finished", result
    assert "implement" in result["completed_stages"]
    stages = [(m["stage"], m["event"]) for m in run.messages if m["type"] == "stage"]
    assert stages[0] == ("requirements", "start") and stages[-1] == ("implement", "end")
    assert "sk-secret-value" not in json.dumps(run.messages)
    assert active_run(root) is None


@pytest.mark.skipif(sys.platform != "linux", reason="looks at /proc")
@pytest.mark.parametrize("how", ["stop", "disconnect"])
def test_a_stop_during_a_model_call_leaves_no_process_and_the_run_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "hang-model")
    root = project(tmp_path)
    run = Run(root)
    pid = sleeper(root)
    assert active_run(root) is not None

    if how == "stop":
        run.worker.stop()
        assert run.messages[-1]["kind"] == "stopped"
    else:
        run.worker.disconnect()
        run.worker.wait(WAIT_S)

    assert gone(pid)
    assert active_run(root) is None
    monkeypatch.delenv("FAKE_WORKER")
    assert Run(root).result()["kind"] == "finished"


def test_a_stop_during_the_interview_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "interview")
    root = project(tmp_path)
    run = Run(root)
    first = run.next("interview")

    run.worker.stop()

    assert run.messages[-1]["kind"] == "stopped"
    assert not run.worker.running
    again = Run(root)
    assert again.next("interview")["round"] == first["round"]
    again.worker.stop()


def test_a_second_run_of_the_project_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from harness.cli import app

    root = project(tmp_path)
    with project_lock(root, "harness run"):
        assert "harness run" in (active_run(root) or "")
        result = Run(root).result()
    assert result["kind"] == "project_busy"
    assert "harness run" in result["messages"][0]

    monkeypatch.setenv("FAKE_WORKER", "interview")
    run = Run(root)
    run.next("interview")
    for command in ("run", "survey"):
        ran = CliRunner().invoke(app, [command, "--project", str(root)])
        assert ran.exit_code == 1, ran.output
        assert "harness ui" in ran.output
    run.worker.stop()


def test_an_escalation_ends_the_run_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "escalate")
    root = project(tmp_path)

    result = Run(root).result()

    assert result["kind"] == "escalation", result
    assert [e.ticket for e in open_escalations(ProjectFolder(root))] == ["T-010"]


@pytest.mark.skipif(sys.platform != "linux", reason="looks at /proc")
def test_a_stop_during_parallel_implementation_leaves_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "hang-parallel")
    folder, _version = make_project(tmp_path, {10: [], 20: []})
    (folder.root / "harness.config.yaml").write_text(CONFIG_YAML, encoding="utf-8")
    run = Run(folder.root)
    pids: list[int] = []
    for unit in ("T-010", "T-020"):
        pids.append(sleeper(folder.root, f"sleeper-{unit}.pid"))

    run.worker.stop()

    assert run.messages[-1]["kind"] == "stopped", run.messages
    assert all(gone(pid) for pid in pids)
    monkeypatch.setenv("FAKE_WORKER", "parallel")
    result = Run(folder.root).result()
    assert result["kind"] == "finished", result
    assert {e.ticket for e in read_progress(folder)} >= {"T-010", "T-020"}


@pytest.mark.skipif(sys.platform != "linux", reason="looks at /proc")
def test_a_killed_server_leaves_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_WORKER", "hang-model")
    root = project(tmp_path)
    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time;from harness.worker_client import Worker;"
            "Worker([sys.executable,'-m','tests.fakes.fake_worker','--project',sys.argv[1]],"
            "lambda m: None);time.sleep(300)",
            str(root),
        ]
    )
    try:
        pid = sleeper(root)
        server.kill()
        server.wait(WAIT_S)
        assert gone(pid)
        deadline = time.monotonic() + WAIT_S
        while active_run(root) is not None:
            assert time.monotonic() < deadline
            time.sleep(0.05)
    finally:
        server.kill()


def test_a_lock_left_by_a_dead_process_is_free(tmp_path: Path) -> None:
    lock_path(tmp_path).write_text("harness run, process 999999", encoding="utf-8")
    assert active_run(tmp_path) is None
    with (
        project_lock(tmp_path, "harness run"),
        pytest.raises(ProjectBusy),
        project_lock(tmp_path, "harness ui"),
    ):
        pass


def test_a_broken_config_and_a_dead_worker_end_with_a_result(tmp_path: Path) -> None:
    root = project(tmp_path, "project: [")
    result = Run(root).result()
    assert result["kind"] == "invalid_config"

    messages: list[dict[str, Any]] = []
    dead = Worker([sys.executable, "-c", "raise SystemExit(3)"], messages.append)
    dead.wait(WAIT_S)
    assert messages[-1]["kind"] == "unexpected_error"
    assert "exit code 3" in messages[-1]["messages"][0]
    dead.send({"type": "stop"})
    dead.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="starts the worker through a shell")
def test_stop_works_although_sigint_was_inherited_as_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "interview")
    root = project(tmp_path)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)  # as in a background shell job
    try:
        run = Run(root)
        run.next("interview")
    finally:
        signal.signal(signal.SIGINT, previous)

    started = time.monotonic()
    run.worker.stop()

    assert run.next("result")["kind"] == "stopped"
    assert time.monotonic() - started < 10


def test_a_lock_that_cannot_be_taken_is_reported_with_its_reason(tmp_path: Path) -> None:
    # no folder above it either, so there is nothing to lock on any system
    run = Run(tmp_path / "gone" / "project")

    result = run.next("result")

    assert result["kind"] == "harness_error"
    assert "cannot be locked" in result["messages"][0]
