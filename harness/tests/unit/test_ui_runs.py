"""The run API of `harness ui` (PBH-32)."""

import json
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from harness.folder import ProjectFolder
from harness.journal import EscalationRecord, current_escalations
from harness.lock import active_run, project_lock
from harness.presets import PresetStore
from harness.ui import render
from harness.ui.app import create_app
from harness.ui.progress import describe_escalation as describe
from tests.fakes.fake_ui import command
from tests.test_e2e_pipeline import CONFIG_YAML
from tests.unit.test_worker import INTERACTIVE, ROOT, WAIT_S, project

HEADERS = {"X-Harness-Token": "secret"}
Get = Callable[[], dict[str, Any]]


class Ui:
    def __init__(self, root: Path, presets: Path) -> None:
        app = create_app(
            root, token="secret", port=80, presets=PresetStore(presets), worker=command
        )
        self.runs = app.state.runs
        self.client = TestClient(app, base_url="http://127.0.0.1", headers=HEADERS)

    def state(self) -> dict[str, Any]:
        response = self.client.get("/api/run")
        assert response.status_code == 200, response.text
        return response.json()

    def wait(self, condition: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
        deadline = time.monotonic() + WAIT_S
        while True:
            state = self.state()
            if condition(state):
                return state
            assert time.monotonic() < deadline, state
            time.sleep(0.05)

    def post(self, address: str, **body: object) -> Any:
        return self.client.post(address, json=body)


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.setenv("FAKE_WORKER", "interview")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return project(tmp_path, INTERACTIVE)


@pytest.fixture
def ui(root: Path, tmp_path: Path) -> Iterator[Ui]:
    opened = Ui(root, tmp_path / "presets")
    yield opened
    opened.runs.shutdown()


def test_nothing_is_started_before_the_project_is_set_up(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    ui = Ui(empty, tmp_path / "presets")

    assert ui.state()["missing"] == ["config", "requirements"]
    response = ui.post("/api/run/start")
    assert response.status_code == 422
    assert response.json()["missing"] == ["config", "requirements"]
    assert ui.post("/api/run/stop").status_code == 409
    assert not ui.runs.shutdown()


def test_start_stop_and_resume(ui: Ui, root: Path) -> None:
    before = ui.state()
    assert not before["running"] and not before["progress"]["started"]

    assert ui.post("/api/run/start").status_code == 200
    state = ui.wait(lambda s: s["request"])
    assert state["request"]["type"] == "interview"
    assert state["running"] and state["holder"] == "harness ui"
    assert state["activity"] == "Waiting for your answers"
    assert state["progress"]["started"]
    assert ui.post("/api/run/start").status_code == 409

    assert ui.post("/api/run/stop").status_code == 200
    state = ui.wait(lambda s: not s["running"])
    assert state["result"]["kind"] == "stopped"
    assert state["holder"] is None and state["request"] is None

    assert ui.post("/api/run/start").status_code == 200
    assert ui.wait(lambda s: s["request"])["stage"] == "concept"


def test_nothing_the_run_reads_can_be_changed_while_it_runs(ui: Ui, root: Path) -> None:
    config = root / "harness.config.yaml"
    requirements = root / "requirements.md"
    before = config.read_bytes(), requirements.read_bytes()
    loaded = ui.client.get("/api/config").json()
    documents = ui.client.get("/api/documents").json()["documents"]
    change = {
        "changes": [{"path": ["budget", "max_usd_per_run"], "value": 950}],
        "documents": [
            {"name": "requirements", "text": "other", "fingerprint": documents[0]["fingerprint"]}
        ],
        "fingerprint": loaded["fingerprint"],
    }

    def refused() -> None:
        attempts: list[tuple[str, dict[str, Any]]] = [
            ("/api/save", change),
            ("/api/presets/save", {"name": "mine", "changes": []}),
            ("/api/presets/delete", {"name": "mine"}),
        ]
        for address, body in attempts:
            response = ui.post(address, **body)
            assert response.status_code == 423, response.text
        assert (config.read_bytes(), requirements.read_bytes()) == before

    with project_lock(root, "harness run"):  # a run in a terminal
        assert ui.client.get("/api/config").json()["locked"].startswith("harness run")
        assert ui.post("/api/run/start").status_code == 409
        refused()
    ui.post("/api/run/start")
    ui.wait(lambda s: s["request"])
    assert ui.client.get("/api/config").json()["locked"] == "harness ui"
    refused()

    ui.post("/api/run/stop")
    ui.wait(lambda s: not s["running"])
    response = ui.post("/api/save", **change)
    assert response.status_code == 200, response.text
    assert requirements.read_text() == "other"


def test_the_run_api_needs_the_token(ui: Ui) -> None:
    for method, address in (
        ("get", "/api/run"),
        ("post", "/api/run/start"),
        ("post", "/api/run/stop"),
    ):
        response = getattr(ui.client, method)(address, headers={"X-Harness-Token": "wrong"})
        assert response.status_code == 401, address
        response = getattr(ui.client, method)(address, headers={"Origin": "http://evil.test"})
        assert response.status_code == 403, address


def test_an_unknown_stage_is_not_rebuilt(ui: Ui) -> None:
    assert ui.post("/api/run/start", from_stage="freeze").status_code == 409


def test_a_project_with_uncommitted_work_is_told_before_anything_is_paid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FAKE_WORKER")
    config = INTERACTIVE + (
        "\nimplementation:\n  parallel_implementation_enabled: true\n  max_parallel_sessions: 2\n"
    )
    root = project(tmp_path, config)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    (root / "mine.py").write_text("X = 1\n", encoding="utf-8")
    ui = Ui(root, tmp_path / "presets")

    ui.post("/api/run/start")
    state = ui.wait(lambda s: s["result"])

    assert state["result"]["kind"] == "project_not_ready"
    assert "mine.py" in state["result"]["messages"][0]
    assert state["result"]["completed_stages"] == []
    assert not (root / "spec").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT")
def test_ctrl_c_on_the_server_stops_the_run_and_says_so(root: Path) -> None:
    server = subprocess.Popen(
        [sys.executable, "-m", "tests.fakes.fake_ui", "ui", "--project", str(root)]
        + ["--no-browser"],
        stdout=subprocess.PIPE,
        text=True,
        cwd=ROOT,
    )
    try:
        assert server.stdout is not None
        found = re.search(r"(http://\S+)/#token=(\S+)", server.stdout.readline())
        assert found
        client = httpx.Client(
            base_url=found[1], headers={"X-Harness-Token": found[2]}, trust_env=False
        )
        client.post("/api/run/start", json={}).raise_for_status()
        deadline = time.monotonic() + WAIT_S
        while not client.get("/api/run").json()["request"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)

        server.send_signal(signal.SIGINT)
        output, _ = server.communicate(timeout=WAIT_S)

        assert "The run was stopped" in output
        assert active_run(root) is None
    finally:
        server.kill()
        server.wait()


ANSWERS = {"items": [{"id": "Q-1", "decision": "answer", "text": "SQLite\nwith backups"}]}


def test_an_interview_round_is_answered_once_and_can_be_read_again(ui: Ui) -> None:
    ui.post("/api/run/start")
    request = ui.wait(lambda s: s["request"])["request"]
    assert request["round"]["part"] == "first" and request["round"]["round"] == 1
    assert ui.client.get("/api/run/interview").json() == {"rounds": []}

    for items in ([], [{"id": "Q-1", "decision": "answer", "text": " "}]):
        refused = ui.post("/api/run/answers", id=request["id"], answers={"items": items})
        assert refused.status_code == 422 and refused.json()["kind"] == "incomplete"
    assert ui.state()["request"]["id"] == request["id"]
    assert ui.post("/api/run/answers", id="other", answers=ANSWERS).status_code == 409

    assert ui.post("/api/run/answers", id=request["id"], answers=ANSWERS).status_code == 200
    second = ui.post("/api/run/answers", id=request["id"], answers=ANSWERS)
    assert second.status_code == 409 and "answered already" in second.json()["error"]

    state = ui.wait(lambda s: s["request"] and s["request"]["type"] == "approval")
    assert state["request"]["stage"] == "concept"
    [earlier] = ui.client.get("/api/run/interview").json()["rounds"]
    assert earlier["asked"]["blocking"][0]["id"] == "Q-1"
    assert earlier["answers"] == ANSWERS


ALL_INTERACTIVE = CONFIG_YAML.replace(": auto_approve", ": interactive")


def approval_of(ui: Ui, stage: str) -> dict[str, Any]:
    state = ui.wait(lambda s: s["result"] or (s["request"] and s["request"].get("stage") == stage))
    assert state["request"], state["result"]
    return state["request"]


def decide(ui: Ui, request: dict[str, Any], **fields: object) -> None:
    response = ui.post("/api/run/decision", id=request["id"], **fields)
    assert response.status_code == 200, response.text


def test_results_are_approved_edited_and_rejected_in_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "")
    root = project(tmp_path, ALL_INTERACTIVE)
    ui = Ui(root, tmp_path / "presets")
    ui.post("/api/run/start")

    request = approval_of(ui, "requirements")
    assert ui.client.get("/api/run/approved").json() == {"results": []}
    for fields in ({"decision": "reject", "feedback": " "}, {"decision": "edit"}):
        refused = ui.post("/api/run/decision", id=request["id"], **fields)
        assert refused.status_code == 422, refused.text
    shown = ui.post("/api/run/approval", id=request["id"]).json()
    assert "build a project API" in shown["html"]
    assert shown["diff_rejected"] is None and shown["diff_approved"] is None
    # an unchanged text is an approval, whatever the page calls it
    decide(ui, request, decision="edit", edited_artifact=request["text"])

    concept = approval_of(ui, "concept")
    again = ui.post("/api/run/decision", id=request["id"], decision="approve")
    assert again.status_code == 409 and "answered already" in again.json()["error"]
    edited = concept["text"] + "\nOne more line.\n"
    assert (
        "+One more line."
        in ui.post("/api/run/approval/diff", id=concept["id"], text=edited).json()["diff"]
    )
    decide(ui, concept, decision="edit", edited_artifact=edited)

    decide(ui, approval_of(ui, "guidelines"), decision="approve")
    tickets = approval_of(ui, "tickets")
    names = [d["name"] for d in ui.post("/api/run/approval", id=tickets["id"]).json()["documents"]]
    assert any(name.startswith("epics/") for name in names) and "000-overview.md" not in names
    decide(ui, tickets, decision="reject", feedback="smaller tickets")
    state = ui.wait(lambda s: s["result"])

    # the tickets were made again, for which the script has no answer left
    assert state["result"]["kind"] == "call_failed", state["result"]
    results = ui.client.get("/api/run/approved").json()["results"]
    assert [r["stage"] for r in results] == ["requirements", "concept", "guidelines"]
    assert "One more line." in results[1]["html"]
    outcomes = json.loads((root / "journal" / "gates.json").read_text(encoding="utf-8"))
    assert [(o["stage"], o["decision"]) for o in outcomes] == [
        ("requirements", "approve"),
        ("survey", "approve"),  # nothing to ask in an empty folder
        ("concept", "edit"),
        ("guidelines", "approve"),
        ("tickets", "reject"),
    ]
    ui.runs.shutdown()


def test_a_document_cannot_run_anything_in_the_page() -> None:
    shown = render.html(
        "<script>alert(1)</script>\n\n<img src=x onerror=alert(1)>\n\n"
        "[go](javascript:alert(1)) ![x](http://evil.test/x.png) [ok](https://example.com)"
    )

    assert "<script" not in shown and "<img" not in shown
    assert 'href="javascript' not in shown
    assert "&lt;script&gt;" in shown
    assert 'href="https://example.com" target="_blank" rel="noopener noreferrer"' in shown


def test_an_open_approval_is_shown_again_without_a_model_call(
    ui: Ui, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "")
    ui.post("/api/run/start")
    first = approval_of(ui, "concept")
    calls = ProjectFolder(root).journal_run_log.read_text(encoding="utf-8")
    ui.post("/api/run/stop")
    ui.wait(lambda s: not s["running"])

    ui.post("/api/run/start")
    again = approval_of(ui, "concept")

    assert again["text"] == first["text"]
    assert ProjectFolder(root).journal_run_log.read_text(encoding="utf-8") == calls


def test_an_escalation_is_answered_once_and_the_run_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "escalate")
    root = project(tmp_path)
    ui = Ui(root, tmp_path / "presets")
    ui.post("/api/run/start")
    state = ui.wait(lambda s: s["result"])
    assert state["result"]["kind"] == "escalation"
    [record] = state["progress"]["state"]["escalations"]
    assert record["ticket"] == "T-010" and not record["drift"]
    effects = {p["action"]: p["effect"] for p in record["proposals"]}
    assert effects and all(effects.values())
    question = {"ticket": "T-010", "timestamp": record["timestamp"]}

    empty = ui.post("/api/run/resolve", **question, answer=" ")
    assert empty.status_code == 422
    unknown = ui.post("/api/run/resolve", **question, choose=99)
    assert unknown.status_code == 409 and "no proposal 99" in unknown.json()["error"]
    with project_lock(root, "harness run"):
        assert ui.post("/api/run/resolve", **question, answer="x").status_code == 423
    assert ui.post("/api/run/resolve", **question, answer="Use a queue").status_code == 200

    again = ui.post("/api/run/resolve", **question, answer="Use a list")
    assert again.status_code == 409 and "answered already" in again.json()["error"]
    assert ui.state()["progress"]["state"]["escalations"] == []
    [resolved] = [e for e in current_escalations(ProjectFolder(root)) if e.resolution is not None]
    assert resolved.resolution == "Use a queue"
    assert ui.post("/api/run/start").status_code == 200
    assert ui.wait(lambda s: s["result"])
    ui.runs.shutdown()


def test_the_questions_of_the_implementer_are_answered_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "ask")
    root = project(tmp_path)
    ui = Ui(root, tmp_path / "presets")
    ui.post("/api/run/start")
    state = ui.wait(lambda s: s["result"])
    [record] = state["progress"]["state"]["escalations"]
    assert [q["question"] for q in record["questions"]] == ["Which store?", "Which port?"]
    question = {"ticket": "T-010", "timestamp": record["timestamp"]}

    short = ui.post("/api/run/resolve", **question, answers=[1])
    assert short.status_code == 409 and "each of the 2" in short.json()["error"]
    assert ui.post("/api/run/resolve", **question, answers=[1, "8080"]).status_code == 200

    [resolved] = [e for e in current_escalations(ProjectFolder(root)) if e.resolution is not None]
    assert resolved.resolution is not None and "Answer: Postgres" in resolved.resolution
    ui.runs.shutdown()


@pytest.mark.parametrize(
    ("ticket", "action", "text"),
    [
        ("T-010", "waive", "Closes: F-001."),
        ("T-010", "accept_argument", "without another review round"),
        (None, "waive", "does not report these again"),
        (None, "add_tickets", "writes tickets for the missing requirements"),
        ("T-010", "split_ticket", "does not split the ticket itself"),
        ("T-010", "change_approach", "change the approach"),
        ("T-010", "amend_criteria", "edit the ticket file"),
        ("T-010", "other", "binding instruction"),
    ],
)
def test_each_proposal_says_what_choosing_it_does(
    ticket: str | None, action: str, text: str
) -> None:
    record = EscalationRecord.model_validate(
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "kind": "drift" if ticket is None else "retry_budget",
            "ticket": ticket,
            "context": "kept on harness/escalated-T-010.",
            "ledger": [
                {"id": "F-001", "severity": "major", "description": "a"},
                {"id": "F-OBJ-1", "severity": "major", "description": "b"},
            ],
            "proposals": [
                {
                    "id": 1,
                    "title": "t",
                    "description": "d",
                    "action": action,
                    "finding_ids": ["F-001", "F-OBJ-1"],
                }
            ],
        }
    )

    shown = describe(record)

    assert text in shown["proposals"][0]["effect"]
    assert "F-OBJ-1" not in shown["proposals"][0]["effect"]
    assert shown["branches"] == ["harness/escalated-T-010"]
    assert shown["drift"] is (ticket is None)


def test_the_next_phase_is_activated_only_when_it_is_next(tmp_path: Path) -> None:
    root = project(tmp_path, CONFIG_YAML + "  phasing: concept_decides\n")
    folder = ProjectFolder(root)
    folder.write_text(
        folder.spec_phasing_yaml,
        "phases:\n- {id: p1, name: One, active: true}\n- {id: p2, name: Two, active: false}\n",
    )
    deferred = folder.spec_tickets_deferred_phase_dir("p2")
    deferred.mkdir(parents=True)
    (deferred / "T-020-later.md").write_text("# T-020\n", encoding="utf-8")
    ui = Ui(root, tmp_path / "presets")

    assert ui.post("/api/run/phase", phase="p3").status_code == 409
    response = ui.post("/api/run/phase", phase="p2")

    assert response.status_code == 200, response.text
    assert (folder.spec_tickets_dir / "T-020-later.md").is_file()
    again = ui.post("/api/run/phase", phase="p2")
    assert again.status_code == 409


def test_only_the_version_made_after_a_rejection_of_this_run_ends_it(
    ui: Ui, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER", "twice")
    ui.post("/api/run/start")
    first = approval_of(ui, "concept")
    assert not first["last_attempt"]
    decide(ui, first, decision="reject", feedback="shorter")
    second = ui.wait(lambda s: s["result"] or (s["request"] and s["request"]["id"] != first["id"]))[
        "request"
    ]
    assert second["second_attempt"] and second["last_attempt"]

    ui.post("/api/run/stop")
    ui.wait(lambda s: not s["running"])
    monkeypatch.setenv("FAKE_WORKER", "")
    ui.post("/api/run/start")
    again = approval_of(ui, "concept")

    # still the new version, but a new run may make one more
    assert again["second_attempt"] and not again["last_attempt"]


def test_a_start_that_fails_leaves_no_run(root: Path, tmp_path: Path) -> None:
    def broken(project: Path, from_stage: str | None) -> list[str]:
        return [str(tmp_path / "no-such-program")]

    app = create_app(
        root, token="secret", port=80, presets=PresetStore(tmp_path / "p"), worker=broken
    )
    client = TestClient(app, base_url="http://127.0.0.1", headers=HEADERS)

    for _ in range(2):
        assert client.post("/api/run/start", json={}).status_code == 422
    assert not client.get("/api/run").json()["running"]
