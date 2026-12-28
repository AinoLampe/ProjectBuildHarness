"""The `harness ui` command and its JSON API (PBH-23)."""

import socket
from pathlib import Path

import pytest
import uvicorn
from starlette.testclient import TestClient
from typer.testing import CliRunner

from harness.cli import app as cli
from harness.config import load_config
from harness.presets import PresetStore
from harness.ui import server as ui_server
from harness.ui.app import TOKEN_HEADER, create_app
from harness.ui.form import FIELDS, HIDDEN, form_definition, leaf_fields

CONFIG = """\
project: { name: a, root: ., requirements: requirements.md }
# keep me
models:
  concept: { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets: { provider: anthropic, model: claude-opus-4-8 }
  implement: { agent: claude-code, model: claude-sonnet-4-6 }
  review: { agent: claude-code, model: claude-opus-4-8 }
"""
BASE = "http://127.0.0.1:8123"
CHANGE = {"path": ["budget", "max_usd_per_run"], "value": 40}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "harness.config.yaml").write_text(CONFIG, encoding="utf-8")
    return folder


def make_client(project: Path, tmp_path: Path) -> TestClient:
    app = create_app(project, token="secret", port=8123, presets=PresetStore(tmp_path / "own"))
    return TestClient(app, base_url=BASE, headers={TOKEN_HEADER: "secret"})


@pytest.fixture
def client(project: Path, tmp_path: Path) -> TestClient:
    return make_client(project, tmp_path)


def fingerprint(client: TestClient) -> str:
    return client.get("/api/config").json()["fingerprint"]


def test_every_config_field_is_described_or_hidden_with_a_reason() -> None:
    paths = {path for path, _ in leaf_fields()}

    assert paths == set(FIELDS) | set(HIDDEN)
    assert not set(FIELDS) & set(HIDDEN)
    assert all(HIDDEN.values())
    assert all(meta.label and meta.help for meta in FIELDS.values())


def test_the_form_definition_takes_types_and_defaults_from_the_model() -> None:
    fields = {f["path"]: f for f in form_definition()["fields"]}  # type: ignore[index, union-attr]

    assert fields["budget.max_usd_per_run"]["default"] == 25
    assert fields["budget.max_usd_per_run"]["min"] == 0
    assert fields["implementation.max_parallel_sessions"]["max"] == 16
    assert fields["models.*.effort"]["choices"] == ["low", "medium", "high", "xhigh", "max"]
    assert fields["implementation.blocking_severities"]["type"] == "multi"
    assert fields["budget.model_rates"]["type"] == "rates"
    assert fields["sandbox.ephemeral"]["type"] == "bool"
    assert fields["sandbox.agent_env_passthrough"]["default"] is None
    assert fields["project.name"]["only_when_creating"]
    assert fields["prompts.template_dir"]["default"] == "harness/prompts"


def test_reading_and_saving_the_config(client: TestClient, project: Path) -> None:
    assert client.get("/api/form").json()["stages"]
    assert client.get("/api/models").json()["aliases"] == ["opus", "sonnet", "haiku"]
    loaded = client.get("/api/config").json()
    assert loaded["exists"] and not loaded["issues"]

    preview = client.post("/api/preview", json={"changes": [CHANGE]}).json()
    assert "max_usd_per_run: 40" in preview["diff"] and preview["issues"] == []
    assert client.post("/api/config/validate", json={"changes": [CHANGE]}).json() == {"issues": []}
    saved = client.post(
        "/api/save", json={"changes": [CHANGE], "fingerprint": loaded["fingerprint"]}
    )

    assert saved.status_code == 200
    assert saved.json()["fingerprint"] == fingerprint(client)
    path = project / "harness.config.yaml"
    assert load_config(path).budget.max_usd_per_run == 40
    assert "# keep me" in path.read_text(encoding="utf-8")


def test_validation_errors_name_the_field(client: TestClient, project: Path) -> None:
    changes = [{"path": ["budget", "max_usd_per_run"], "value": -1}]

    validated = client.post("/api/config/validate", json={"changes": changes}).json()
    saved = client.post("/api/save", json={"changes": changes, "fingerprint": fingerprint(client)})

    assert validated["issues"][0]["field"] == "budget.max_usd_per_run"
    assert saved.status_code == 422
    assert saved.json()["issues"] == validated["issues"]
    assert (project / "harness.config.yaml").read_text(encoding="utf-8") == CONFIG


def test_a_file_changed_elsewhere_is_not_overwritten(client: TestClient, project: Path) -> None:
    before = fingerprint(client)
    path = project / "harness.config.yaml"
    path.write_text(CONFIG + "# by hand\n", encoding="utf-8")

    saved = client.post("/api/save", json={"changes": [CHANGE], "fingerprint": before})

    assert saved.status_code == 409 and saved.json()["kind"] == "conflict"
    assert path.read_text(encoding="utf-8") == CONFIG + "# by hand\n"


def test_broken_yaml_is_reported_with_its_line(client: TestClient, project: Path) -> None:
    (project / "harness.config.yaml").write_text("models: [\n", encoding="utf-8")

    loaded = client.get("/api/config").json()
    preview = client.post("/api/preview", json={"changes": [CHANGE]})

    assert "line" in loaded["yaml_error"]
    assert preview.status_code == 422 and "line" in preview.json()["error"]


@pytest.mark.parametrize(
    "body", [b"", b"[]", b'{"changes": [{"path": "a"}]}', b'{"changes": [{"path": []}]}', b"{"]
)
def test_a_request_that_is_not_understood(client: TestClient, body: bytes) -> None:
    response = client.post("/api/config/validate", content=body)

    assert response.status_code in (400, 422)
    assert response.json()["error"]


def test_a_new_project_gets_the_unused_required_fields(tmp_path: Path) -> None:
    folder = tmp_path / "new"
    folder.mkdir()
    client = make_client(folder, tmp_path)
    assert client.get("/api/config").json()["exists"] is False
    applied = client.post(
        "/api/presets/apply",
        json={
            "name": "Subscription – balanced",
            "changes": [{"path": ["project", "name"], "value": "n"}],
        },
    ).json()

    saved = client.post("/api/save", json={"changes": applied["changes"], "fingerprint": None})

    assert saved.status_code == 200, saved.json()
    config = load_config(folder / "harness.config.yaml")
    assert config.project.name == "n" and config.runtime.backend == "claude_subscription"


def test_presets_are_listed_applied_saved_and_deleted(client: TestClient) -> None:
    own = {"name": "mine", "description": "d", "changes": [CHANGE]}
    assert client.post("/api/presets/save", json=own).json() == {"name": "mine"}
    assert client.post("/api/presets/save", json=own).json()["kind"] == "exists"
    assert client.post("/api/presets/save", json=own | {"overwrite": True}).status_code == 200
    listed = client.get("/api/presets").json()
    assert [p["name"] for p in listed["presets"] if not p["builtin"]] == ["mine"]
    assert listed["broken"] == []

    pending = [{"path": ["gates", "concept"], "value": "auto_approve"}]
    changes = client.post("/api/presets/apply", json={"name": "mine", "changes": pending}).json()[
        "changes"
    ]

    assert pending[0] in changes and CHANGE in changes
    assert client.post("/api/presets/delete", json={"name": "mine"}).json() == {}
    assert client.post("/api/presets/delete", json={"name": "mine"}).json()["kind"] == "preset"


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({TOKEN_HEADER: ""}, 401),
        ({TOKEN_HEADER: "wrong"}, 401),
        ({"host": "evil.example:8123"}, 403),
        ({"host": "127.0.0.1:9999"}, 403),
        ({"origin": "http://evil.example"}, 403),
        ({"origin": "null"}, 403),
    ],
)
def test_foreign_requests_are_rejected_and_change_nothing(
    client: TestClient, project: Path, headers: dict[str, str], status: int
) -> None:
    body = {"changes": [CHANGE], "fingerprint": fingerprint(client)}

    response = client.post("/api/save", json=body, headers=headers)

    assert response.status_code == status
    assert (project / "harness.config.yaml").read_text(encoding="utf-8") == CONFIG


def test_the_page_needs_no_token_but_the_right_host(client: TestClient) -> None:
    page = client.get("/", headers={TOKEN_HEADER: ""})

    assert page.status_code == 200 and "secret" not in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/", headers={"host": "localhost:8123"}).status_code == 200


def test_no_credential_value_is_returned(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-do-not-show")

    for address in ("/api/form", "/api/models", "/api/config", "/api/presets"):
        response = client.get(address)
        assert "sk-do-not-show" not in response.text and '"secret"' not in response.text


def test_the_command_serves_and_prints_the_address(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: list[str] = []
    opened: list[str] = []

    def run(_: uvicorn.Server, sockets: list[socket.socket]) -> None:
        served.append(sockets[0].getsockname()[0])

    def open_browser(url: str) -> bool:
        opened.append(url)
        return False

    monkeypatch.setattr(uvicorn.Server, "run", run)
    monkeypatch.setattr("webbrowser.open", open_browser)

    result = CliRunner().invoke(cli, ["ui", "--project", str(project)])
    quiet = CliRunner().invoke(cli, ["ui", "--project", str(project), "--no-browser"])

    assert result.exit_code == 0 and quiet.exit_code == 0
    assert served == ["127.0.0.1", "127.0.0.1"]
    assert len(opened) == 1 and opened[0] in result.output
    assert "No browser could be opened" in result.output
    assert opened[0].split("#")[1] not in quiet.output  # a new token per start


def test_ctrl_c_ends_the_command_quietly(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(self: object, sockets: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn.Server, "run", interrupt)

    result = CliRunner().invoke(cli, ["ui", "--project", str(project), "--no-browser"])

    assert result.exit_code == 0


def test_a_missing_folder_or_a_taken_port_is_said_clearly(tmp_path: Path, project: Path) -> None:
    missing = CliRunner().invoke(cli, ["ui", "--project", str(tmp_path / "none")])
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = str(taken.getsockname()[1])
        occupied = CliRunner().invoke(cli, ["ui", "--project", str(project), "--port", port])

    assert missing.exit_code == 1 and "no project folder" in missing.output
    assert occupied.exit_code == 1 and port in occupied.output


def test_port_80_is_accepted_without_the_port(project: Path) -> None:
    app = create_app(project, token="secret", port=80)
    client = TestClient(app, base_url="http://127.0.0.1", headers={TOKEN_HEADER: "secret"})

    assert client.get("/api/config").status_code == 200


def test_an_empty_config_file_can_be_completed(tmp_path: Path) -> None:
    (tmp_path / "harness.config.yaml").write_text("", encoding="utf-8")
    client = make_client(tmp_path, tmp_path)
    applied = client.post(
        "/api/presets/apply",
        json={
            "name": "Subscription – balanced",
            "changes": [{"path": ["project", "name"], "value": "n"}],
        },
    ).json()

    body = {"changes": applied["changes"], "fingerprint": fingerprint(client)}
    saved = client.post("/api/save", json=body)

    assert saved.status_code == 200, saved.json()
    assert load_config(tmp_path / "harness.config.yaml").project.name == "n"


def test_a_preset_file_with_a_date_is_reported(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "own").mkdir()
    (tmp_path / "own" / "d.yaml").write_text(
        "name: d\nconfig: { brainstorm: { max_rounds: 2024-01-01 } }\n", encoding="utf-8"
    )

    listed = client.get("/api/presets").json()

    assert [b["file"] for b in listed["broken"]] == ["d.yaml"]


def test_a_partly_done_save_is_said(
    client: TestClient, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(path: Path, content: bytes, expected: str | None) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("harness.ui.app.write_unchanged_since", fail)
    text = {"name": "instructions", "text": "x", "fingerprint": None}
    body = {"changes": [CHANGE], "fingerprint": fingerprint(client), "documents": [text]}

    partial = client.post("/api/save", json=body)
    alone = client.post("/api/save", json={"fingerprint": None, "documents": [text]})

    assert partial.json()["kind"] == "partial" and "disk full" in partial.json()["error"]
    assert load_config(project / "harness.config.yaml").budget.max_usd_per_run == 40
    assert alone.json()["kind"] == "config"


def test_the_default_port_is_fixed_and_the_next_free_one_if_it_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with ui_server.listen(0) as probe:
        taken = probe.getsockname()[1]
        monkeypatch.setattr(ui_server, "DEFAULT_PORT", taken)
        with ui_server.listen_default() as next_one:
            assert taken < next_one.getsockname()[1] < taken + 20

        monkeypatch.setattr(ui_server, "_TRIED", 1)  # nothing free near it
        with ui_server.listen_default() as any_one:
            assert any_one.getsockname()[1] != taken

    with ui_server.listen_default() as default:
        assert default.getsockname()[1] == taken
