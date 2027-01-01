"""PBH-43: an interrupted stage must not pass as complete on the next run."""

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from harness.adapters.text import GenerationResult
from harness.cli import app
from harness.completion import mark_unfinished, unfinished_stages
from harness.folder import ProjectFolder
from harness.freeze import latest_version, read_frozen
from harness.gates import ApprovalRequest, GateResponse
from harness.journal import edited_before_rerun, read_progress
from harness.orchestrator import Orchestrator
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.pipeline import build_orchestrator
from tests.fakes.scripts import text_script

# the part of the full text script each stage starts at
_FROM = {"requirements": 0, "survey": 0, "concept": 0, "guidelines": 4, "tickets": 6, "freeze": 6}


class Interrupted(Exception):
    """Stands in for a crash, Ctrl-C or a killed process."""


def _interrupt_write(monkeypatch: pytest.MonkeyPatch, matches: str) -> None:
    """Interrupt the first write of a file whose posix path ends like `matches`."""
    original = ProjectFolder.write_text
    pending = [True]

    def _write(self: ProjectFolder, path: Path, text: str) -> Any:
        if pending and path.match(matches):
            pending.clear()
            raise Interrupted(matches)
        return original(self, path, text)

    monkeypatch.setattr(ProjectFolder, "write_text", _write)


def _resume(tmp_path: Path, stage: str) -> tuple[Orchestrator, ProjectFolder]:
    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path, text_script_override=text_script()[_FROM[stage] :]
    )
    return orchestrator, folder


def _assert_complete(folder: ProjectFolder) -> None:
    assert unfinished_stages(folder) == []
    for path in (
        folder.spec_requirements_normalised_md,
        folder.spec_requirements_normalised_json,
        folder.spec_concept_md,
        folder.spec_phasing_yaml,
        folder.spec_guidelines_md,
        folder.spec_checks_yaml,
        folder.spec_tickets_dir / "000-overview.md",
    ):
        assert path.is_file(), path
    assert list(folder.spec_tickets_dir.glob("010-*.md"))
    assert list(folder.spec_tickets_epics_dir.glob("E01-*.md"))
    version = latest_version(folder)
    assert version is not None
    read_frozen(folder, version)
    assert "T-010" in {e.ticket for e in read_progress(folder)}


@pytest.mark.parametrize(
    ("stage", "write"),
    [
        ("requirements", "spec/requirements-normalised.json"),
        ("survey", "spec/project-state.json"),
        ("concept", "spec/phasing.yaml"),
        ("guidelines", "spec/checks.yaml"),
        ("tickets", "tickets/epics/E01-*.md"),
        ("tickets", "tickets/010-*.md"),
        ("freeze", ".lock/*/guidelines.md"),
    ],
)
def test_a_stage_interrupted_between_its_steps_is_completed_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, write: str
) -> None:
    first, folder, _text, _coding = build_orchestrator(tmp_path)
    _interrupt_write(monkeypatch, write)
    with pytest.raises(Interrupted):
        first.run()

    # the interview had finished: its results are reused, not asked for again
    second, folder = _resume(tmp_path, "guidelines" if stage == "concept" else stage)
    result = second.run()

    assert not result.halted
    _assert_complete(folder)


def test_a_usage_limit_in_the_comparison_does_not_skip_it(tmp_path: Path) -> None:
    script = text_script()
    script[5] = Interrupted("usage limit")  # the comparison with the concept
    first, folder, _text, _coding = build_orchestrator(tmp_path, text_script_override=script)
    assert first.run().halt_reason == "call_failed"
    assert folder.spec_guidelines_md.is_file()
    assert unfinished_stages(folder) == ["guidelines"]

    second, folder = _resume(tmp_path, "guidelines")
    second.run()

    adapter = second.guidelines_adapter
    assert isinstance(adapter, FakeTextAdapter)
    templates = [name for name, _version in adapter.templates]
    assert templates[:2] == ["guidelines", "guidelines_consolidation"]
    assert list(folder.spec_invalidated_dir.glob("interrupted-*/guidelines.md"))


def test_an_invalid_ticket_name_writes_no_ticket_at_all(tmp_path: Path) -> None:
    script = text_script()
    last = script[-1]
    assert isinstance(last, GenerationResult)
    bad = GenerationResult(last.text.replace('"slug": "', '"slug": "' + "x" * 260, 1), last.usage)
    assert bad.text != last.text
    script[-1] = bad
    script.append(bad)  # the name is also invalid when asked again (PBH-65)
    first, folder, _text, _coding = build_orchestrator(tmp_path, text_script_override=script)

    with pytest.raises(Exception, match="invalid slug"):
        first.run()

    assert not folder.spec_tickets_dir.exists()


def test_an_incomplete_freeze_is_replaced(tmp_path: Path) -> None:
    first, folder, _text, _coding = build_orchestrator(tmp_path)
    broken = folder.spec_lock_dir / "20250101T000000Z"
    broken.mkdir(parents=True)
    (broken / "concept.md").write_text("half", encoding="utf-8")
    assert latest_version(folder) is None

    assert not first.run().halted
    _assert_complete(folder)


def test_an_interrupted_regeneration_keeps_the_rejection_feedback(tmp_path: Path) -> None:
    decisions = ["reject"]

    def io(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        if decisions and artifact.startswith("# Guidelines"):
            decisions.pop()
            return GateResponse(decision="reject", feedback="use SQLite")
        return GateResponse(decision="approve")

    script = text_script()
    script.insert(6, Interrupted("usage limit"))  # the regeneration after the rejection
    config = CONFIG_YAML + "\ngates:\n  guidelines: interactive\n"
    first, _folder, _text, _coding = build_orchestrator(
        tmp_path, config_text=config, gate_io=io, text_script_override=script
    )
    assert first.run().halt_reason == "call_failed"

    second, _folder, text, _coding = build_orchestrator(
        tmp_path, config_text=config, gate_io=io, text_script_override=script_from_guidelines()
    )
    assert not second.run().halted

    assert "use SQLite" in text.calls[0][0]


def script_from_guidelines() -> list[GenerationResult | Exception]:
    return text_script()[_FROM["guidelines"] :]


def test_an_interrupted_refreeze_is_done_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, folder, _text, _coding = build_orchestrator(tmp_path)
    assert not first.run().halted
    old = latest_version(folder)
    concept = folder.spec_concept_md
    concept.write_text(concept.read_text("utf-8") + "\nOne more thing.\n", encoding="utf-8")
    original = ProjectFolder.write_json_atomic

    def _write(self: ProjectFolder, path: Path, data: Any) -> None:
        if path.name == "manifest.json":
            raise Interrupted("manifest")
        original(self, path, data)

    second, folder, _text, _coding = build_orchestrator(tmp_path)
    monkeypatch.setattr(ProjectFolder, "write_json_atomic", _write)
    with pytest.raises(Interrupted):
        second.run()
    assert latest_version(folder) == old
    assert not folder.spec_tickets_dir.exists()  # already invalidated
    monkeypatch.setattr(ProjectFolder, "write_json_atomic", original)

    third, folder = _resume(tmp_path, "freeze")
    assert not third.run().halted
    assert latest_version(folder) != old
    assert list(folder.spec_tickets_dir.glob("010-*.md"))


def test_the_gate_command_refuses_an_unfinished_stage(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    mark_unfinished(folder, "guidelines")

    result = CliRunner().invoke(
        app, ["gate", "--project", str(tmp_path), "--stage", "guidelines", "--approve"]
    )

    assert result.exit_code == 1
    assert "has not finished" in result.output


def _interrupted_guidelines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectFolder:
    """Interrupted after `guidelines.md` and before `checks.yaml`."""
    first, folder, _text, _coding = build_orchestrator(tmp_path)
    _interrupt_write(monkeypatch, "spec/checks.yaml")
    with pytest.raises(Interrupted):
        first.run()
    return folder


def _edit(path: Path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + "\nmy own rule\n", encoding="utf-8")


@pytest.mark.parametrize("edited", [True, False])
def test_the_message_names_each_file_and_says_if_it_was_edited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    folder = _interrupted_guidelines(tmp_path, monkeypatch)
    if edited:
        _edit(folder.spec_guidelines_md)
    second, folder = _resume(tmp_path, "guidelines")
    notices: list[str] = []
    second.on_notice = notices.append

    second.run()

    [message] = [n for n in notices if "did not finish" in n]
    assert "spec/guidelines.md" in message
    assert ("changed after the stage wrote it" in message) == edited
    [copy] = folder.spec_invalidated_dir.glob("interrupted-*/guidelines.md")
    assert ("my own rule" in copy.read_text(encoding="utf-8")) == edited


def test_an_edit_is_pointed_out_before_the_new_result_is_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _interrupted_guidelines(tmp_path, monkeypatch)
    _edit(folder.spec_guidelines_md)
    second, folder = _resume(tmp_path, "guidelines")
    seen: list[str] = []
    second.on_notice = seen.append

    def approve(_request: ApprovalRequest) -> GateResponse:
        seen.append("<gate>")
        return GateResponse("approve")

    second.gate_io = approve
    # also where the gate would approve on its own
    second.config.gates.guidelines = "auto_approve"

    second.run()

    before_gate = seen[: seen.index("<gate>")]
    assert any("your version of spec/guidelines.md" in n for n in before_gate)


def test_the_reminder_ends_with_the_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _interrupted_guidelines(tmp_path, monkeypatch)
    _edit(folder.spec_guidelines_md)
    second, folder = _resume(tmp_path, "guidelines")
    second.gate_io = lambda _artifact: GateResponse("approve")
    second.run()

    assert edited_before_rerun(folder, "guidelines") == []


def test_an_edit_is_pointed_out_although_the_shown_file_comes_out_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, folder, _text, _coding = build_orchestrator(tmp_path)
    first.run()
    first, folder = _resume(tmp_path, "tickets")
    first.invalidate_from("tickets")
    _interrupt_write(monkeypatch, "tickets/010-*.md")
    with pytest.raises(Interrupted):
        first.run()
    [epic] = folder.spec_tickets_epics_dir.glob("E01-*.md")
    _edit(epic)
    second, folder = _resume(tmp_path, "tickets")
    asked: list[str] = []

    def approve(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        asked.append(artifact)
        return GateResponse("approve")

    second.gate_io = approve

    second.run()

    assert asked
    assert edited_before_rerun(folder, "tickets") == []


@pytest.mark.parametrize("path", ["run --from", "older harness"])
def test_an_edit_is_noted_on_every_way_to_start_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    folder = _interrupted_guidelines(tmp_path, monkeypatch)
    _edit(folder.spec_guidelines_md)
    second, folder = _resume(tmp_path, "guidelines")
    if path == "older harness":
        (folder.journal_dir / "written.json").unlink()
    else:
        second.invalidate_from("guidelines")
    asked: list[str] = []
    second.on_notice = asked.append

    def approve(request: ApprovalRequest) -> GateResponse:
        asked.append("<gate>")
        return GateResponse("approve")

    second.gate_io = approve

    second.run()

    before_gate = asked[: asked.index("<gate>")]
    assert any("spec/guidelines.md is in spec/.invalidated/" in n for n in before_gate)
