"""Stage 0a requirements normalisation (T-680): the pure coverage logic, the
stage itself, and its place in the pipeline (gate, freeze, consumers)."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.claude_code import ReviewResult
from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import app
from harness.contracts import (
    Epic,
    EpicPlan,
    NormalisedRequirements,
    RequirementItem,
)
from harness.core.clock import FrozenClock
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.freeze import latest_version, read_frozen
from harness.gates import ApprovalRequest, GateResponse
from harness.journal import latest_gate_outcome, read_decisions, read_increment, read_run_log
from harness.stages.requirements import (
    CoverageReport,
    RequirementsStage,
    check_coverage,
    parse_ambiguity_lines,
    parse_requirement_lines,
    passthrough_requirements,
    render_normalised_md,
    split_atoms,
)
from harness.stages.survey import SurveyStage
from harness.stages.tickets import render_epic_md, uncovered_must_requirements
from tests.fakes.fake_coding import ScriptedRun, agent_ok
from tests.fakes.fake_inspector import FakeInspector, inspect_result
from tests.fakes.fake_reviewer import finding, ledger
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import (
    epic_json,
    plan_result,
    single_epic_script,
    ticket_json,
    tickets_result,
)
from tests.unit.test_cli import StubOrchestrator, seed_project
from tests.unit.test_orchestrator import CONFIG_YAML, setup_orchestrator

FIXED = datetime(2026, 1, 1, tzinfo=UTC)

THREE_BULLETS = (
    "# My project\n\n"
    "- Users can sign in with an e-mail address.\n"
    "- The API answers within 200 ms.\n"
    "- Data must be stored in Postgres.\n"
)


def item(
    item_id: str, text: str, source: str, priority: str = "must", kind: str = "functional"
) -> RequirementItem:
    return RequirementItem.model_validate(
        {"id": item_id, "kind": kind, "text": text, "source": source, "priority": priority}
    )


def normalised_json(
    items: list[RequirementItem], *, ambiguities: Sequence[Mapping[str, object]] | None = None
) -> str:
    return json.dumps(
        {
            "title": "My project",
            "summary": "A small service.",
            "requirements": [i.model_dump(mode="json") for i in items],
            "ambiguities": ambiguities or [],
        }
    )


def three_items() -> list[RequirementItem]:
    return [
        item("R-001", "Users sign in by e-mail.", "Users can sign in with an e-mail address."),
        item("R-002", "The API responds in 200 ms.", "The API answers within 200 ms.", "should"),
        item("R-003", "Data is stored in Postgres.", "Data must be stored in Postgres."),
    ]


def reply(text: str) -> GenerationResult:
    return GenerationResult(text=text, usage=TokenUsage(10, 10))


# -- pure logic ------------------------------------------------------------


def test_split_atoms_takes_sentences_and_bullets_and_skips_headings() -> None:
    text = "# Title\n\nFirst sentence. Second one!\n\n- bullet one\n1. numbered two\n---\n"
    assert split_atoms(text) == ["First sentence.", "Second one!", "bullet one", "numbered two"]


def test_split_atoms_does_not_split_after_an_abbreviation() -> None:
    assert split_atoms("Use e.g. the standard library.") == ["Use e.g. the standard library."]


def test_an_atom_is_covered_by_a_normalised_substring_or_by_token_overlap() -> None:
    atoms = ["Users can sign in with an e-mail address.", "The API answers within 200 ms."]
    items = [
        item("R-001", "x", "users can SIGN IN with an e-mail address"),  # substring
        item("R-002", "y", "the API answers in under 200 ms"),  # 4 of 5 tokens overlap
    ]
    assert check_coverage(atoms, items).clean


def test_an_uncovered_atom_is_reported() -> None:
    atoms = ["Users can sign in.", "Data must be stored in Postgres."]
    report = check_coverage(atoms, [item("R-001", "x", "Users can sign in.")])
    assert report.uncovered_atoms == ["Data must be stored in Postgres."]
    assert report.ungrounded_ids == []


def test_an_item_whose_source_is_not_in_the_original_is_ungrounded() -> None:
    atoms = ["Users can sign in."]
    items = [
        item("R-001", "x", "Users can sign in."),
        item("R-002", "invented", "The system shall also export PDFs nightly."),
    ]
    report = check_coverage(atoms, items)
    assert report.ungrounded_ids == ["R-002"]
    assert report.uncovered_atoms == []


def test_a_draft_source_is_grounded_against_the_draft_only() -> None:
    items = [item("R-001", "x", "draft: The gateway terminates TLS.")]
    assert check_coverage([], items, draft_atoms=["The gateway terminates TLS."]).clean
    assert check_coverage([], items).ungrounded_ids == ["R-001"]


def test_an_atom_the_model_listed_as_unclassified_is_not_a_gap() -> None:
    report = check_coverage(
        ["Something odd."], [item("R-001", "x", "other")], unclassified=["Something odd."]
    )
    assert report.uncovered_atoms == []


def test_render_puts_sections_in_order_and_shows_the_gaps() -> None:
    model = NormalisedRequirements.model_validate(
        {
            "title": "T",
            "summary": "S",
            "goals": ["g"],
            "requirements": [i.model_dump() for i in three_items()],
            "out_of_scope": ["mobile"],
            "glossary": {"API": "the service"},
            "ambiguities": [{"id": "AMB-1", "requirement_ids": ["R-002"], "question": "Which?"}],
            "unclassified": ["odd line"],
        }
    )
    text = render_normalised_md(
        model, CoverageReport(uncovered_atoms=["lost sentence"], ungrounded_ids=["R-003"])
    )
    headings = [line for line in text.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Summary",
        "## Goals",
        "## Requirements",
        "## Out of scope",
        "## Glossary",
        "## Flagged ambiguities",
        "## Not classified — please check",
        "## Unsourced — possible invention",
    ]
    assert "- odd line" in text and "- lost sentence" in text
    assert "R-003: Data is stored in Postgres." in text


def test_requirement_and_ambiguity_lines_round_trip_through_the_markdown() -> None:
    model = NormalisedRequirements.model_validate(
        {
            "requirements": [i.model_dump() for i in three_items()],
            "ambiguities": [{"id": "AMB-1", "requirement_ids": ["R-002"], "question": "Which?"}],
        }
    )
    text = render_normalised_md(model, CoverageReport())
    lines = parse_requirement_lines(text)
    assert [(ln.id, ln.priority) for ln in lines] == [
        ("R-001", "must"),
        ("R-002", "should"),
        ("R-003", "must"),
    ]
    assert parse_ambiguity_lines(text) == ["AMB-1: Which?"]


def test_passthrough_makes_one_functional_requirement_per_atom() -> None:
    model = passthrough_requirements(["One.", "Two."])
    assert [(i.id, i.kind, i.text == i.source) for i in model.requirements] == [
        ("R-001", "functional", True),
        ("R-002", "functional", True),
    ]
    with pytest.raises(StageError):
        passthrough_requirements([])


def test_requirement_ids_must_look_like_r_nnn() -> None:
    with pytest.raises(ValueError, match="R-001"):
        item("REQ-1", "x", "y")


def test_uncovered_must_requirements_ignores_should_and_could() -> None:
    model = NormalisedRequirements.model_validate(
        {"requirements": [i.model_dump() for i in three_items()]}
    )
    md = render_normalised_md(model, CoverageReport())
    plan = EpicPlan.model_validate(
        {"overview_md": "o", "epics": [epic_json("E01", requirement_ids=["R-001"])]}
    )
    assert uncovered_must_requirements(plan, md) == ["R-003"]  # R-002 is only `should`
    assert uncovered_must_requirements(plan, "") == []


# -- the stage -------------------------------------------------------------


def stage_for(
    tmp_path: Path,
    *,
    mode: str = "model",
    requirements: str = THREE_BULLETS,
    draft: Path | None = None,
) -> tuple[RequirementsStage, ProjectFolder]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, requirements)
    return (
        RequirementsStage(folder=folder, clock=FrozenClock(FIXED), mode=mode, concept_draft=draft),
        folder,
    )


def test_model_mode_normalises_three_bullets_with_one_call(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path)
    adapter = FakeTextAdapter(script=[reply(normalised_json(three_items()))])

    stage.run(folder, adapter, "")

    assert len(adapter.calls) == 1
    assert adapter.templates[0][0] == "requirements_normalise"
    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert [ln.id for ln in parse_requirement_lines(text)] == ["R-001", "R-002", "R-003"]
    assert 'Source: "Users can sign in with an e-mail address."' in text
    data = json.loads(folder.read_text(folder.spec_requirements_normalised_json) or "")
    assert [r["id"] for r in data["requirements"]] == ["R-001", "R-002", "R-003"]
    assert "Not classified" not in text and read_decisions(folder) == []


def test_the_original_requirements_file_is_never_modified(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path)
    before = folder.requirements_md.read_bytes()
    stage.run(folder, FakeTextAdapter(script=[reply(normalised_json(three_items()))]), "")
    assert folder.requirements_md.read_bytes() == before


def test_a_gap_triggers_exactly_one_re_ask_naming_the_atom_and_the_repair_is_used(
    tmp_path: Path,
) -> None:
    stage, folder = stage_for(tmp_path)
    adapter = FakeTextAdapter(
        script=[reply(normalised_json(three_items()[:2])), reply(normalised_json(three_items()))]
    )

    stage.run(folder, adapter, "")

    assert len(adapter.calls) == 2
    assert "Data must be stored in Postgres." in adapter.calls[1][0]
    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert "R-003" in text and "Not classified" not in text
    assert read_decisions(folder) == []


def test_a_gap_that_survives_the_re_ask_is_shown_and_recorded_not_dropped(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path)
    adapter = FakeTextAdapter(
        script=[
            reply(normalised_json(three_items()[:2])),
            reply(normalised_json(three_items()[:2])),
        ]
    )

    stage.run(folder, adapter, "")

    assert len(adapter.calls) == 2  # exactly one re-ask, no loop
    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert "## Not classified — please check" in text
    assert "Data must be stored in Postgres." in text
    decisions = read_decisions(folder)
    assert len(decisions) == 1 and "1 original statement(s)" in decisions[0].conflict


def test_an_invented_requirement_is_flagged_unsourced_after_the_re_ask(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path)
    invented = [*three_items(), item("R-004", "Export PDFs.", "The system exports PDFs nightly.")]
    adapter = FakeTextAdapter(
        script=[reply(normalised_json(invented)), reply(normalised_json(invented))]
    )

    stage.run(folder, adapter, "")

    assert "R-004" in adapter.calls[1][0]
    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert "## Unsourced — possible invention" in text
    assert len(read_decisions(folder)) == 1


def test_an_unparseable_re_ask_keeps_the_first_result_without_crashing(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path)
    adapter = FakeTextAdapter(
        script=[reply(normalised_json(three_items()[:2])), reply("nope"), reply("still nope")]
    )

    stage.run(folder, adapter, "")

    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert "## Not classified — please check" in text
    assert len(read_decisions(folder)) == 1


def test_passthrough_mode_makes_no_adapter_call(tmp_path: Path) -> None:
    stage, folder = stage_for(tmp_path, mode="passthrough")
    adapter = FakeTextAdapter(script=[])

    stage.run(folder, adapter, "")

    assert adapter.calls == []
    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert [ln.id for ln in parse_requirement_lines(text)] == ["R-001", "R-002", "R-003"]


def test_a_draft_concept_yields_items_with_draft_sources(tmp_path: Path) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text("# Draft\n\nThe gateway terminates TLS.\n", encoding="utf-8")
    stage, folder = stage_for(tmp_path, draft=draft)
    items = [
        *three_items(),
        item("R-004", "TLS at the gateway.", "draft: The gateway terminates TLS."),
    ]
    adapter = FakeTextAdapter(script=[reply(normalised_json(items))])

    stage.run(folder, adapter, "")

    assert len(adapter.calls) == 1  # grounded in the draft: no re-ask
    assert "The gateway terminates TLS." in adapter.calls[0][0]
    text = folder.read_text(folder.spec_requirements_normalised_md) or ""
    assert 'Source: "draft: The gateway terminates TLS."' in text
    assert "Unsourced" not in text


# -- in the pipeline -------------------------------------------------------

MODEL_CONFIG = CONFIG_YAML.replace("mode: passthrough", "mode: model").replace(
    "gates:\n  requirements: auto_approve", "gates:\n  requirements: interactive"
)
ONE_ITEM = [item("R-001", "Build a thing.", "build a thing")]


def model_orchestrator(
    tmp_path: Path, *, items: list[RequirementItem] | None = None, ambiguities: bool = False
):  # noqa: ANN202
    orchestrator, folder, text, coding = setup_orchestrator(tmp_path, config_text=MODEL_CONFIG)
    ambiguity = [{"id": "AMB-1", "requirement_ids": ["R-001"], "question": "Which thing?"}]
    first = reply(
        normalised_json(items or ONE_ITEM, ambiguities=ambiguity if ambiguities else None)
    )
    text.queue(first, front=True)
    return orchestrator, folder, text, coding


def test_the_model_path_runs_first_logs_under_requirements_and_shows_the_gate(
    tmp_path: Path,
) -> None:
    orchestrator, folder, text, _coding = model_orchestrator(tmp_path)
    shown: list[str] = []

    def gate(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        shown.append(artifact)
        return GateResponse(decision="approve")

    orchestrator.gate_io = gate

    result = orchestrator.run()

    assert result.completed_stages[0] == "requirements"
    assert shown == [folder.read_text(folder.spec_requirements_normalised_md)]
    entries = [e for e in read_run_log(folder) if e.stage == "requirements" and e.event is None]
    assert [e.prompt_template for e in entries] == ["requirements_normalise"]
    outcome = latest_gate_outcome(folder, "requirements")
    assert outcome is not None and outcome.decision == "approve"
    assert text.templates[0][0] == "requirements_normalise"


def test_the_gate_can_be_skipped_with_auto_approve(tmp_path: Path) -> None:
    orchestrator, _folder, _text, _coding = model_orchestrator(tmp_path)
    orchestrator.config.gates.requirements = "auto_approve"

    def never(_request: ApprovalRequest) -> GateResponse:
        raise AssertionError("the gate must not be shown")

    orchestrator.gate_io = never
    assert orchestrator.run().halted is False


def test_consumers_see_the_normalised_text_and_the_flagged_ambiguities(tmp_path: Path) -> None:
    orchestrator, _folder, text, _coding = model_orchestrator(tmp_path, ambiguities=True)

    orchestrator.run()

    by_template = {
        name: prompt for (name, _v), (prompt, _f) in zip(text.templates, text.calls, strict=True)
    }
    brainstorm = by_template["brainstorm"]
    assert "**R-001**" in brainstorm  # the normalised markdown
    assert "AMB-1: Which thing?" in brainstorm  # the flagged ambiguities
    concept = by_template["concept_write"]
    assert "**R-001**" in concept  # normalised
    assert "build a thing" in concept.split("Original requirements")[1]  # and verbatim
    assert "**R-001**" in by_template["epic_plan"]


def test_the_increment_id_is_the_hash_of_the_original_requirements(tmp_path: Path) -> None:
    import hashlib

    orchestrator, folder, _text, _coding = model_orchestrator(tmp_path)
    orchestrator.run()
    record = read_increment(folder)
    assert record is not None
    assert record.requirements_sha256 == hashlib.sha256(b"build a thing").hexdigest()


def test_the_normalised_file_is_frozen_with_the_spec(tmp_path: Path) -> None:
    orchestrator, folder, _text, _coding = model_orchestrator(tmp_path)
    orchestrator.run()
    version = latest_version(folder)
    assert version is not None
    frozen = read_frozen(folder, version)
    assert frozen.requirements_hash is not None
    assert frozen.requirements_text == folder.read_text(folder.spec_requirements_normalised_md)


def test_a_spec_frozen_without_normalised_requirements_loads_with_none(tmp_path: Path) -> None:
    from harness.freeze import freeze_spec

    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_concept_md, "c")
    folder.write_text(folder.spec_guidelines_md, "g")
    version = freeze_spec(folder, FrozenClock(FIXED)).version
    manifest = folder.spec_lock_dir / version / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    del data["requirements_hash"]  # an old manifest
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert read_frozen(folder, version).requirements_hash is None


def test_a_hand_edit_of_the_approved_file_re_gates_re_freezes_and_invalidates_downstream(
    tmp_path: Path,
) -> None:
    orchestrator, folder, text, coding = model_orchestrator(tmp_path)
    orchestrator.run()
    first_version = latest_version(folder)
    first_outcome = latest_gate_outcome(folder, "requirements")
    assert first_outcome is not None
    shown: list[str] = []

    def gate(request: ApprovalRequest) -> GateResponse:
        artifact = request.text
        shown.append(artifact)
        return GateResponse(decision="approve")

    orchestrator.gate_io = gate
    edited = (folder.read_text(folder.spec_requirements_normalised_md) or "") + "\n- extra note\n"
    folder.write_text(folder.spec_requirements_normalised_md, edited)
    text.queue(*single_epic_script())
    coding.queue(ScriptedRun(agent_ok("again")), ScriptedRun(agent_ok("again")))

    orchestrator.run()

    assert shown == [edited]  # re-gated against the edited content
    new_outcome = latest_gate_outcome(folder, "requirements")
    assert new_outcome is not None and new_outcome.artifact_hash != first_outcome.artifact_hash
    assert latest_version(folder) != first_version  # re-frozen
    assert any(d.conflict.startswith("concept/guidelines") for d in read_decisions(folder))
    assert list(folder.spec_invalidated_dir.glob("*/tickets"))  # downstream moved aside


def test_run_from_requirements_moves_both_artifacts_and_everything_downstream_aside(
    tmp_path: Path,
) -> None:
    orchestrator, folder, _text, _coding = model_orchestrator(tmp_path)
    orchestrator.run()

    orchestrator.invalidate_from("requirements")

    for path in (
        folder.spec_requirements_normalised_md,
        folder.spec_requirements_normalised_json,
        folder.spec_concept_md,
        folder.spec_guidelines_md,
        folder.spec_tickets_dir,
        tmp_path / "tickets.zip",
    ):
        assert not path.exists(), path
    moved = list(folder.spec_invalidated_dir.glob("manual-*/requirements-normalised.md"))
    assert len(moved) == 1
    assert folder.requirements_md.read_text(encoding="utf-8") == "build a thing"


def test_the_survey_prompt_uses_the_normalised_text(tmp_path: Path) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "raw original words")
    folder.write_text(
        folder.spec_requirements_normalised_md,
        "# Normalised\n\n- **R-001** (must, functional): x\n",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    inspector = FakeInspector([inspect_result()])

    SurveyStage(folder=folder, clock=FrozenClock(FIXED), mode="existing").run(folder, inspector, "")

    assert "**R-001**" in inspector.prompts[0]
    assert "raw original words" not in inspector.prompts[0]


# -- epic coverage ---------------------------------------------------------

TWO_BULLETS = "- First thing must exist.\n- Second thing must exist.\n"


def two_requirement_orchestrator(tmp_path: Path, plans: list[list[str]]):  # noqa: ANN202
    config = CONFIG_YAML  # passthrough: R-001 and R-002, both `must`
    orchestrator, folder, text, _coding = setup_orchestrator(tmp_path, config_text=config)
    folder.write_text(folder.requirements_md, TWO_BULLETS)
    text.keep_pending(6)  # drop the default Stage 2 script (after the consolidation call)
    for ids in plans:
        text.queue(plan_result(epic_json(requirement_ids=ids)))
    text.queue(tickets_result(ticket_json("010", "thing")))
    return orchestrator, folder, text


def test_an_uncovered_must_requirement_triggers_one_re_ask_and_a_covered_plan_is_written(
    tmp_path: Path,
) -> None:
    orchestrator, folder, text = two_requirement_orchestrator(
        tmp_path, [["R-001"], ["R-001", "R-002"]]
    )

    orchestrator.run()

    plan_calls = [
        p
        for (name, _v), (p, _f) in zip(text.templates, text.calls, strict=True)
        if name == "epic_plan"
    ]
    assert len(plan_calls) == 2 and "R-002" in plan_calls[1]
    epic_file = next(folder.spec_tickets_epics_dir.glob("E01*.md")).read_text(encoding="utf-8")
    assert "### Requirements\n- R-001\n- R-002" in epic_file


def test_a_plan_that_still_leaves_a_must_requirement_uncovered_names_it(tmp_path: Path) -> None:
    orchestrator, _folder, _text = two_requirement_orchestrator(tmp_path, [["R-001"], ["R-001"]])
    with pytest.raises(StageError, match="R-002"):
        orchestrator.run()


def test_render_epic_md_lists_the_requirement_ids() -> None:
    epic = Epic.model_validate(epic_json(requirement_ids=["R-004"]))
    assert "### Requirements\n- R-004" in render_epic_md(epic)
    assert "### Requirements" not in render_epic_md(
        Epic.model_validate(epic_json(requirement_ids=[]))
    )


# -- final acceptance ------------------------------------------------------


def test_final_acceptance_gets_a_checklist_and_a_per_requirement_drift_escalation(
    tmp_path: Path,
) -> None:
    prompts: list[str] = []

    class PerRequirementReviewer:
        def review(
            self,
            ticket: str,
            diff_paths: list[Path],
            criteria: str,
            objective_results: str,
            prompt: str,
        ) -> ReviewResult:
            if ticket == "__final_acceptance__":
                prompts.append(prompt)
                drift = finding("F-001", "major", "second thing missing", location="R-002")
                return ReviewResult(findings=ledger(drift), usage=TokenUsage(0, 0), cost_usd=0.0)
            return ReviewResult(findings=ledger(), usage=TokenUsage(0, 0), cost_usd=0.0)

    orchestrator, _folder, _text = two_requirement_orchestrator(tmp_path, [["R-001", "R-002"]])
    orchestrator.reviewer_adapter = PerRequirementReviewer()

    result = orchestrator.run()

    assert "- R-002 (must): Second thing must exist." in prompts[0]
    assert "First thing must exist." in prompts[0]  # the original is still the authority
    assert result.warnings and "R-002" in result.warnings[0]


# -- CLI -------------------------------------------------------------------


def test_run_from_requirements_is_accepted_by_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness.orchestrator import OrchestratorResult

    seed_project(tmp_path)
    stub = StubOrchestrator(OrchestratorResult(completed_stages=[], halted=False, halt_reason=None))

    def build(_folder: object, _config: object, _clock: object) -> StubOrchestrator:
        return stub

    monkeypatch.setattr(cli_module, "build_orchestrator", build)

    result = CliRunner().invoke(app, ["run", "--project", str(tmp_path), "--from", "requirements"])

    assert result.exit_code == 0, result.output
    assert stub.invalidated_from == "requirements"


def test_status_shows_requirement_counts_ambiguities_and_the_gate_state(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    model = NormalisedRequirements.model_validate(
        {
            "requirements": [i.model_dump() for i in three_items()],
            "ambiguities": [{"id": "AMB-1", "requirement_ids": [], "question": "Which?"}],
        }
    )
    folder.write_text(
        folder.spec_requirements_normalised_md, render_normalised_md(model, CoverageReport())
    )

    result = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Requirements: 3 (2 must, 1 should); 1 flagged ambiguity(ies)" in result.stdout
    assert "AMB-1: Which?" in result.stdout
    assert "- requirements: pending" in result.stdout


def test_status_says_so_when_nothing_is_normalised_yet(tmp_path: Path) -> None:
    seed_project(tmp_path)
    result = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Requirements: (not normalised yet)" in result.stdout
