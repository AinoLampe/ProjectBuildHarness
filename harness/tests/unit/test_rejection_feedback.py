"""PBH-37: feedback from a rejected approval is used, once."""

from functools import partial
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import app
from harness.core.errors import GateRejected
from harness.folder import ProjectFolder
from harness.freeze import latest_version
from harness.gates import GatePolicy, GateResponse
from harness.orchestrator import Orchestrator
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_inspector import FakeInspector, inspect_result
from tests.fakes.fake_interview import ALL_READY_JSON
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import epic_json, plan_result, ticket_json, tickets_result
from tests.fakes.pipeline import setup_orchestrator
from tests.fakes.scripts import (
    CONSOLIDATION_NO_CONFLICT,
    GUIDELINES_TEXT,
    NO_BLOCKING,
    READY_CONCEPT,
)

FEEDBACK = "Use PostgreSQL"


def _text(*texts: str) -> list[GenerationResult | Exception]:
    return [GenerationResult(text=t, usage=TokenUsage(10, 10)) for t in texts]


def _built(tmp_path: Path) -> tuple[Orchestrator, ProjectFolder, FakeTextAdapter]:
    orchestrator, folder, text, _coding = setup_orchestrator(tmp_path)
    orchestrator.run()
    folder.write_text(folder.harness_config_yaml, CONFIG_YAML)
    return orchestrator, folder, text


def _reject(folder: ProjectFolder, stage: str) -> None:
    result = CliRunner().invoke(
        app, ["gate", "--project", str(folder.root), "--stage", stage, "--reject", FEEDBACK]
    )
    assert result.exit_code == 3, result.output


def _ensure(orchestrator: Orchestrator, folder: ProjectFolder, stage: str, policy: GatePolicy):
    path = {
        "concept": folder.spec_concept_md,
        "guidelines": folder.spec_guidelines_md,
        "tickets": folder.spec_tickets_dir / "000-overview.md",
    }[stage]
    version = latest_version(folder)
    assert version is not None
    generate = {
        "concept": orchestrator._generate_concept,  # pyright: ignore[reportPrivateUsage]
        "guidelines": orchestrator._generate_guidelines,  # pyright: ignore[reportPrivateUsage]
        "tickets": partial(
            orchestrator._generate_tickets,  # pyright: ignore[reportPrivateUsage]
            frozen_version=version,
        ),
    }[stage]
    orchestrator._approvals.ensure_stage_gated(stage, path, policy, generate)  # pyright: ignore[reportPrivateUsage]


ANSWERS = {
    "concept": _text(NO_BLOCKING, READY_CONCEPT, NO_BLOCKING, ALL_READY_JSON),
    "guidelines": _text(GUIDELINES_TEXT, CONSOLIDATION_NO_CONFLICT),
    "tickets": [
        plan_result(epic_json()),
        tickets_result(ticket_json("010", "other-name")),
    ],
}


@pytest.mark.parametrize("stage", ["concept", "guidelines", "tickets"])
def test_a_rejection_by_harness_gate_is_used_once(tmp_path: Path, stage: str) -> None:
    orchestrator, folder, text = _built(tmp_path)
    _reject(folder, stage)
    text.keep_pending(0)
    text.queue(*ANSWERS[stage])
    before = len(text.calls)

    _ensure(orchestrator, folder, stage, "auto_approve")

    assert any(FEEDBACK in prompt for prompt, _files in text.calls[before:])
    after = len(text.calls)
    _ensure(orchestrator, folder, stage, "auto_approve")
    assert len(text.calls) == after
    if stage == "tickets":
        names = [p.name for p in folder.spec_tickets_dir.glob("[0-9]*.md")]
        assert sorted(names) == ["000-overview.md", "010-other-name.md"]


def test_an_edited_file_is_shown_and_not_overwritten(tmp_path: Path) -> None:
    orchestrator, folder, text = _built(tmp_path)
    _reject(folder, "concept")
    folder.write_text(folder.spec_concept_md, READY_CONCEPT + "\nMy own change.\n")
    shown: list[str] = []
    orchestrator.gate_io = lambda artifact: (shown.append(artifact.text), GateResponse("approve"))[
        1
    ]
    before = len(text.calls)

    _ensure(orchestrator, folder, "concept", "interactive")

    assert len(text.calls) == before
    assert "My own change." in shown[0]


def test_feedback_is_used_after_a_second_rejection(tmp_path: Path) -> None:
    orchestrator, folder, text = _built(tmp_path)
    _reject(folder, "concept")
    text.keep_pending(0)
    text.queue(*ANSWERS["concept"], *ANSWERS["concept"])
    answers = iter(["first", "second"])
    orchestrator.gate_io = lambda artifact: GateResponse("reject", feedback=next(answers))

    with pytest.raises(GateRejected):
        _ensure(orchestrator, folder, "concept", "interactive")
    text.queue(*ANSWERS["concept"])
    before = len(text.calls)
    orchestrator.gate_io = lambda artifact: GateResponse("approve")
    _ensure(orchestrator, folder, "concept", "interactive")

    assert any("second" in prompt for prompt, _files in text.calls[before:])


def test_survey_feedback_is_part_of_the_second_prompt(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    config = CONFIG_YAML.replace("gates:\n", "gates:\n  survey: interactive\n")
    orchestrator, _folder, _text_adapter, _coding = setup_orchestrator(tmp_path, config_text=config)
    inspector = FakeInspector([inspect_result(), inspect_result()])
    orchestrator.inspector_adapter = inspector
    answers = iter([GateResponse("reject", feedback=FEEDBACK), GateResponse("approve")])
    orchestrator.gate_io = lambda artifact: next(answers)

    orchestrator.run()

    assert FEEDBACK not in inspector.prompts[0] and FEEDBACK in inspector.prompts[1]


def test_feedback_on_a_drafted_concept_revises_the_draft(tmp_path: Path) -> None:
    config = CONFIG_YAML.replace("root: .\n", "root: .\n  concept_draft: draft.md\n")
    (tmp_path / "draft.md").write_text(READY_CONCEPT, encoding="utf-8")
    orchestrator, folder, text, _coding = setup_orchestrator(tmp_path, config_text=config)
    orchestrator.inspector_adapter = FakeInspector([inspect_result()])
    text.keep_pending(0)
    text.queue(*_text(NO_BLOCKING, NO_BLOCKING, ALL_READY_JSON))
    text.queue(*_text(NO_BLOCKING, READY_CONCEPT, NO_BLOCKING, ALL_READY_JSON))
    answers = iter([GateResponse("reject", feedback=FEEDBACK), GateResponse("approve")])
    orchestrator.gate_io = lambda artifact: GateResponse("approve")
    orchestrator._ensure_survey()  # pyright: ignore[reportPrivateUsage]
    orchestrator.gate_io = lambda artifact: next(answers)

    orchestrator._approvals.ensure_stage_gated(  # pyright: ignore[reportPrivateUsage]
        "concept",
        folder.spec_concept_md,
        "interactive",
        orchestrator._generate_concept,  # pyright: ignore[reportPrivateUsage]
    )

    revisions = [
        prompt
        for (prompt, _files), (name, _v) in zip(text.calls, text.templates, strict=True)
        if name == "concept_revise"
    ]
    assert len(revisions) == 1 and FEEDBACK in revisions[0]


def _edit(path: Path, note: str = "my note") -> None:
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    path.write_text(before + f"\n{note}\n", encoding="utf-8")


def _files(folder: ProjectFolder, stage: str) -> list[Path]:
    """The files of a stage a user may edit, besides the one that is approved."""
    if stage == "tickets":
        return sorted(
            p
            for p in folder.spec_tickets_dir.rglob("*")
            if p.is_file() and p.name != "000-overview.md"
        )
    if stage == "concept":
        return [folder.spec_open_questions_md]
    return [folder.spec_checks_yaml]


@pytest.mark.parametrize(
    ("stage", "kind"),
    [("tickets", "010-"), ("tickets", "E01"), ("concept", ""), ("guidelines", "")],
)
def test_an_edit_to_another_file_of_the_stage_counts(tmp_path: Path, stage: str, kind: str) -> None:
    orchestrator, folder, text = _built(tmp_path)
    _reject(folder, stage)
    names = [p.name for p in _files(folder, stage)]
    matching = [p for p in _files(folder, stage) if p.name.startswith(kind)]
    assert matching, names
    edited = matching[0]
    _edit(edited)
    calls = len(text.calls)

    _ensure(orchestrator, folder, stage, "auto_approve")

    assert len(text.calls) == calls, "nothing is generated again"
    assert edited.read_text(encoding="utf-8").endswith("my note\n")


def test_status_shows_an_edited_ticket_after_a_rejection_as_pending(tmp_path: Path) -> None:
    _orchestrator, folder, _text_adapter = _built(tmp_path)
    _reject(folder, "tickets")
    status = ["status", "--project", str(folder.root)]
    assert "  - tickets: reject" in CliRunner().invoke(app, status).stdout

    _edit(_files(folder, "tickets")[0])

    assert "  - tickets: pending" in CliRunner().invoke(app, status).stdout


@pytest.mark.parametrize(
    ("stage", "name", "source"),
    [("guidelines", "checks.yaml", "guidelines.md"), ("concept", "phasing.yaml", "concept.md")],
)
def test_an_edit_to_a_derived_file_is_kept_as_a_copy_and_named(
    tmp_path: Path, stage: str, name: str, source: str
) -> None:
    orchestrator, folder, _text_adapter = _built(tmp_path)
    notices: list[str] = []
    orchestrator.on_notice = notices.append
    _reject(folder, stage)
    _edit(folder.spec_dir / name, "# my note")

    _ensure(orchestrator, folder, stage, "auto_approve")

    assert any(name in notice and source in notice for notice in notices)
    [copy] = folder.spec_invalidated_dir.glob(f"edited-*/{name}")
    assert copy.read_text(encoding="utf-8").endswith("my note\n")


def test_phase_waits_for_an_unused_rejection(tmp_path: Path) -> None:
    _orchestrator, folder, _text_adapter = _built(tmp_path)
    _reject(folder, "concept")
    assert "implementation:\n" in CONFIG_YAML
    folder.write_text(
        folder.harness_config_yaml,
        CONFIG_YAML.replace("implementation:\n", "implementation:\n  phasing: concept_decides\n"),
    )
    folder.write_text(
        folder.spec_phasing_yaml,
        "phases:\n- id: P1\n  active: true\n- id: P2\n  active: false\n",
    )
    before = folder.spec_phasing_yaml.read_text(encoding="utf-8")

    result = CliRunner().invoke(app, ["phase", "--next", "--project", str(folder.root)])

    assert result.exit_code == 1
    assert "rejected" in result.output
    assert folder.spec_phasing_yaml.read_text(encoding="utf-8") == before
