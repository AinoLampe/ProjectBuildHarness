"""Reading and writing requirements.md and instructions.md over the API (PBH-27)."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from harness.folder import ProjectFolder
from harness.journal import IncrementRecord, write_increment
from harness.presets import PresetStore
from harness.ui.app import TOKEN_HEADER, create_app


def make_client(project: Path) -> TestClient:
    app = create_app(project, token="secret", port=8123, presets=PresetStore(project / "own"))
    return TestClient(app, base_url="http://127.0.0.1:8123", headers={TOKEN_HEADER: "secret"})


def loaded(client: TestClient, name: str) -> dict[str, object]:
    documents = client.get("/api/documents").json()["documents"]
    return next(d for d in documents if d["name"] == name)


def edit(client: TestClient, name: str, text: str) -> dict[str, object]:
    return {"name": name, "text": text, "fingerprint": loaded(client, name)["fingerprint"]}


def save(client: TestClient, *edits: dict[str, object]) -> int:
    body = {"fingerprint": None, "documents": list(edits)}
    return client.post("/api/save", json=body).status_code


@pytest.mark.parametrize(
    ("before", "text", "after"),
    [
        (None, "ä\n", "ä\n".encode()),
        (b"a\r\nb\r\n", "a\nc\n", b"a\r\nc\r\n"),
        (b"\xef\xbb\xbfa\n", "b\n", b"\xef\xbb\xbfb\n"),
        (b"a\r\nb", "a\nb", b"a\r\nb"),
        (b"a", "", b""),
    ],
)
def test_saving_keeps_the_encoding_and_line_endings(
    tmp_path: Path, before: bytes | None, text: str, after: bytes
) -> None:
    path = tmp_path / "requirements.md"
    if before is not None:
        path.write_bytes(before)
    client = make_client(tmp_path)

    assert save(client, edit(client, "requirements", text)) == 200

    assert path.read_bytes() == after


def test_an_unchanged_or_empty_new_text_is_not_written(tmp_path: Path) -> None:
    (tmp_path / "requirements.md").write_bytes(b"a\r\n")
    before = (tmp_path / "requirements.md").stat().st_mtime_ns
    client = make_client(tmp_path)

    assert (
        save(client, edit(client, "requirements", "a\n"), edit(client, "instructions", "")) == 200
    )

    assert (tmp_path / "requirements.md").stat().st_mtime_ns == before
    assert not (tmp_path / "instructions.md").exists()


def test_one_conflict_writes_nothing(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    first = edit(client, "instructions", "mine")
    second = edit(client, "requirements", "mine")
    (tmp_path / "requirements.md").write_text("theirs", encoding="utf-8")

    assert save(client, first, second) == 409

    assert not (tmp_path / "instructions.md").exists()
    assert (tmp_path / "requirements.md").read_text(encoding="utf-8") == "theirs"


@pytest.mark.parametrize("name", ["../secret", "harness.config.yaml", "/etc/passwd", ""])
def test_no_other_file_can_be_named(tmp_path: Path, name: str) -> None:
    client = make_client(tmp_path)
    body = {"documents": [{"name": name, "text": "x", "fingerprint": None}]}

    for address in ("/api/preview", "/api/save"):
        assert client.post(address, json=body | {"fingerprint": None}).status_code == 400
    assert list(tmp_path.iterdir()) == []


def test_a_file_that_is_not_utf8_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / "requirements.md").write_bytes(b"\xff\xfe")
    client = make_client(tmp_path)

    document = loaded(client, "requirements")

    assert "cannot be read" in str(document["error"])
    assert save(client, {"name": "requirements", "text": "x", "fingerprint": None}) == 409
    assert (tmp_path / "requirements.md").read_bytes() == b"\xff\xfe"


def test_the_token_is_needed(tmp_path: Path) -> None:
    client = make_client(tmp_path)

    assert client.get("/api/documents", headers={TOKEN_HEADER: "no"}).status_code == 401
    assert client.get("/api/documents", headers={"host": "evil.example"}).status_code == 403


def preview(client: TestClient, *edits: dict[str, object]) -> dict[str, object]:
    return client.post("/api/preview", json={"documents": list(edits)}).json()


def test_the_preview_shows_the_difference_and_writes_nothing(tmp_path: Path) -> None:
    (tmp_path / "requirements.md").write_bytes(b"one\r\n")
    client = make_client(tmp_path)

    result = preview(
        client, edit(client, "requirements", "two\n"), edit(client, "instructions", "")
    )

    assert [d["name"] for d in result["documents"]] == ["requirements"]  # type: ignore[index, union-attr]
    assert "-one" in str(result["documents"]) and "+two" in str(result["documents"])
    assert result["diff"] == "" and result["new_increment"] is False
    assert (tmp_path / "requirements.md").read_bytes() == b"one\r\n"


@pytest.mark.parametrize(
    ("name", "text", "starts"),
    [
        ("requirements", "two\n", True),
        ("requirements", "one\n", False),  # nothing changed
        ("instructions", "two\n", False),
    ],
)
def test_a_new_increment_only_for_really_changed_requirements(
    tmp_path: Path, name: str, text: str, starts: bool
) -> None:
    (tmp_path / "requirements.md").write_bytes(b"one\r\n")
    write_increment(
        ProjectFolder(tmp_path),
        IncrementRecord(
            id="inc-0001",
            requirements_sha256=hashlib.sha256(b"one\n").hexdigest(),
            started_at=datetime.now(UTC),
        ),
    )
    client = make_client(tmp_path)

    assert client.get("/api/documents").json()["increment"] == "inc-0001"
    assert preview(client, edit(client, name, text))["new_increment"] is starts


def test_text_changed_back_to_the_increment_starts_none(tmp_path: Path) -> None:
    (tmp_path / "requirements.md").write_text("edited by hand\n", encoding="utf-8")
    write_increment(
        ProjectFolder(tmp_path),
        IncrementRecord(
            id="inc-0001",
            requirements_sha256=hashlib.sha256(b"one\n").hexdigest(),
            started_at=datetime.now(UTC),
        ),
    )
    client = make_client(tmp_path)

    assert preview(client, edit(client, "requirements", "one\n"))["new_increment"] is False


def test_a_preview_of_a_stale_text_is_a_conflict(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    stale = edit(client, "requirements", "mine")
    (tmp_path / "requirements.md").write_text("theirs", encoding="utf-8")

    response = client.post("/api/preview", json={"documents": [stale]})

    assert response.status_code == 409 and response.json()["kind"] == "conflict"
