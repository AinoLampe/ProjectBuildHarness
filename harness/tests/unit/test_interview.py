"""Interview hardening (T-630): the structured loop through the concept
stage, draft-concept mode, `open-questions.md` rendering, and the CLI input
paths (`--answers-file`, interactive prompts, editor-backed edits)."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.cli import answers_file_ask_user, app, interactive_ask_user, interactive_gate_io
from harness.config import HarnessConfig, load_config
from harness.contracts import (
    InterviewAnswers,
    InterviewRound,
    ItemDecision,
    OpenQuestions,
    parse_structured,
    render_open_questions_md,
)
from harness.core.clock import Clock, FrozenClock
from harness.core.errors import ConfigError, StageError
from harness.editor import edit_text
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest
from harness.journal import read_decisions
from harness.orchestrator import OrchestratorResult
from harness.stages.concept import ConceptStage
from tests.fakes.fake_interview import (
    ALL_READY_JSON,
    NO_BLOCKING_JSON,
    questions_json,
    scripted_answers,
)
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.launcher import python_launcher
from tests.unit.test_cli import VALID_CONFIG, StubOrchestrator, seed_project
from tests.unit.test_concept_stage import READY_CONCEPT_WITH_PHASING, gen

FIXED = datetime(2026, 1, 1, tzinfo=UTC)

ROUND_ONE = questions_json(
    assumptions=(("A-1", "low", "Single relational DB."),),
    blocking=(("Q-1", "high", "Auth: cookies or JWT?"),),
    suggestions=(("S-1", "low", "Add response caching."),),
)
ROUND_TWO = questions_json(assumptions=(("A-1", "low", "Single relational DB."),))


def seeded_folder(tmp_path: Path) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    return folder


def make_stage(folder: ProjectFolder, ask: object, **kwargs: object) -> ConceptStage:
    return ConceptStage(
        folder=folder,
        max_rounds=3,
        ask_user=ask,  # type: ignore[arg-type]
        phasing_policy="concept_decides",
        clock=FrozenClock(FIXED),
        **kwargs,  # type: ignore[arg-type]
    )


def test_interview_items_are_tracked_and_the_writer_sees_questions_with_answers(
    tmp_path: Path,
) -> None:
    folder = seeded_folder(tmp_path)
    adapter = FakeTextAdapter(
        script=[
            gen(ROUND_ONE),  # brainstorm round 1
            gen(ROUND_TWO),  # brainstorm round 2: the rejected assumption was carried
            gen(NO_BLOCKING_JSON),  # brainstorm round 3: everything answered
            gen(READY_CONCEPT_WITH_PHASING),  # concept write
            gen(NO_BLOCKING_JSON),  # self-review
            gen(ALL_READY_JSON),  # readiness
        ]
    )
    asked: list[InterviewRound] = []
    ask = scripted_answers(
        [
            ItemDecision(id="Q-1", decision="answer", text="JWT"),
            ItemDecision(id="A-1", decision="reject"),
            ItemDecision(id="S-1", decision="accept"),
        ],
        [ItemDecision(id="Q-A-1", decision="answer", text="Postgres 16")],
        asked=asked,
    )

    make_stage(folder, ask).run(folder, adapter, "")

    prompts = {
        name: prompt
        for (prompt, _f), (name, _v) in zip(adapter.calls, adapter.templates, strict=True)
    }
    round_two_prompt = adapter.calls[1][0]
    assert "A-1: REJECTED" in round_two_prompt  # round 2's prompt tells the model
    assert [q.id for q in asked[1].blocking] == ["Q-A-1"]  # ...and the user must answer it
    writer = prompts["concept_write"]
    assert "Q: Auth: cookies or JWT?\nA: JWT" in writer  # the answer with its question
    assert "Accepted suggestion S-1: Add response caching." in writer
    assert "Postgres 16" in writer
    decisions = [d.resolution for d in read_decisions(folder)]
    assert decisions == [
        "assumption A-1 rejected: Single relational DB.",
        "suggestion S-1 accepted: Add response caching.",
    ]
    assert all(d.ticket is None for d in read_decisions(folder))


def test_open_questions_md_is_rendered_from_the_validated_structure(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    adapter = FakeTextAdapter(
        script=[
            gen(ROUND_TWO),
            gen(READY_CONCEPT_WITH_PHASING),
            gen(NO_BLOCKING_JSON),
            gen(ALL_READY_JSON),
        ]
    )

    make_stage(folder, scripted_answers()).run(folder, adapter, "")

    text = folder.spec_open_questions_md.read_text(encoding="utf-8")
    assert "## Assumptions (proceeding unless corrected)" in text
    assert "## Decisions needed (blocking)" in text
    assert "## Suggested improvements (optional)" in text
    assert "- [A-1] [low] Single relational DB." in text


def test_render_open_questions_md_lists_ids_and_severities_in_three_sections() -> None:
    questions = parse_structured(ROUND_ONE, OpenQuestions)
    text = render_open_questions_md(questions)
    assert (
        text.index("## Assumptions")
        < text.index("## Decisions needed")
        < text.index("## Suggested improvements")
    )
    assert "- [Q-1] [high] Auth: cookies or JWT?" in text
    assert "- [S-1] [low] Add response caching." in text


def test_prose_instead_of_the_json_is_re_asked_once_then_fails(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    adapter = FakeTextAdapter(
        script=[gen("## Decisions needed (blocking)\n- nope"), gen("still prose")]
    )

    with pytest.raises(StageError, match="OpenQuestions"):
        make_stage(folder, scripted_answers()).run(folder, adapter, "")

    assert len(adapter.calls) == 2  # the call + exactly one bounded re-ask


def test_draft_concept_is_interviewed_and_revised_not_rewritten(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    draft = folder.root / "my-draft.md"
    folder.write_text(draft, "# My draft concept\nPython service.\n")
    revised = READY_CONCEPT_WITH_PHASING + "\n## Draft notes\nKept the author's structure.\n"
    adapter = FakeTextAdapter(
        script=[
            gen(ROUND_ONE),  # brainstorm round 1 (interviews the draft)
            gen(NO_BLOCKING_JSON),  # brainstorm round 2
            gen(revised),  # concept_revise: folds the answers into the draft
            gen(NO_BLOCKING_JSON),  # self-review
            gen(ALL_READY_JSON),  # readiness
        ]
    )
    ask = scripted_answers(
        [
            ItemDecision(id="Q-1", decision="answer", text="JWT"),
            ItemDecision(id="A-1", decision="accept"),
            ItemDecision(id="S-1", decision="reject"),
        ]
    )
    stage = make_stage(folder, ask, concept_draft=draft)

    assert draft in stage.inputs
    stage.run(folder, adapter, "")

    assert [t for t, _ in adapter.templates] == [
        "brainstorm",
        "brainstorm",
        "concept_revise",
        "concept_self_review",
        "concept_readiness",
    ]  # no concept_write
    assert "# My draft concept" in adapter.calls[0][0]  # the draft is in the brainstorm prompt
    revise_prompt = adapter.calls[2][0]
    assert "# My draft concept" in revise_prompt and "user-supplied draft" in revise_prompt
    assert "Q: Auth: cookies or JWT?\nA: JWT" in revise_prompt
    assert "Kept the author's structure." in folder.spec_concept_md.read_text(encoding="utf-8")
    assert folder.spec_phasing_yaml.is_file() and folder.spec_open_questions_md.is_file()
    assert any("my-draft.md" in d.resolution for d in read_decisions(folder))


def test_draft_without_any_resolution_goes_straight_to_self_review(tmp_path: Path) -> None:
    folder = seeded_folder(tmp_path)
    draft = folder.root / "draft.md"
    folder.write_text(draft, READY_CONCEPT_WITH_PHASING)
    adapter = FakeTextAdapter(
        script=[gen(NO_BLOCKING_JSON), gen(NO_BLOCKING_JSON), gen(ALL_READY_JSON)]
    )

    make_stage(folder, scripted_answers(), concept_draft=draft).run(folder, adapter, "")

    assert [t for t, _ in adapter.templates] == [
        "brainstorm",
        "concept_self_review",
        "concept_readiness",
    ]
    assert folder.spec_concept_md.read_text(encoding="utf-8") == READY_CONCEPT_WITH_PHASING


def test_concept_draft_config_defaults_to_none_and_resolves_against_the_root(
    tmp_path: Path,
) -> None:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.harness_config_yaml, VALID_CONFIG)
    assert load_config(folder.harness_config_yaml).project.concept_draft is None
    folder.write_text(
        folder.harness_config_yaml,
        VALID_CONFIG.replace(
            "  requirements: requirements.md",
            "  requirements: requirements.md\n  concept_draft: d.md",
        ),
    )
    draft = load_config(folder.harness_config_yaml).project.concept_draft
    assert draft == Path("d.md")
    assert draft is not None
    assert folder.resolve_project_path(draft) == tmp_path / "d.md"
    absolute = Path("/abs/d.md").resolve()  # with a drive letter on Windows
    assert folder.resolve_project_path(absolute) == absolute


# --- CLI input ---------------------------------------------------------------------------


def make_round() -> InterviewRound:
    return InterviewRound(**parse_structured(ROUND_ONE, OpenQuestions).model_dump(), round=1)


def drive[T](call: Callable[[], T], *, input_text: str) -> T:
    """Run a prompt-using function inside a throwaway typer app with `input_text`
    as the terminal input."""
    wrapper = typer.Typer()
    results: list[T] = []

    def go() -> None:
        results.append(call())

    wrapper.command()(go)

    outcome = CliRunner().invoke(wrapper, [], input=input_text)
    assert outcome.exit_code == 0, outcome.output
    return results[0]


def test_interactive_ask_walks_each_item_with_defaults_for_assumptions_and_suggestions() -> None:
    # Q-1 needs text; A-1 blank = accept; S-1 reject
    answers = drive(lambda: interactive_ask_user(make_round()), input_text="JWT\n\nreject\n")
    assert {(i.id, i.decision, i.text) for i in answers.items} == {
        ("Q-1", "answer", "JWT"),
        ("A-1", "accept", ""),
        ("S-1", "reject", ""),
    }


def test_interactive_blocking_question_reprompts_until_answered_and_supports_defer() -> None:
    answers = drive(lambda: interactive_ask_user(make_round()), input_text="\n!defer\n\n\n")
    assert ("Q-1", "defer") in {(i.id, i.decision) for i in answers.items}


def test_interactive_edit_reply_opens_the_editor_for_multi_line_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_edit(_initial: str) -> str:
        return "line one\nline two\n"

    monkeypatch.setattr(cli_module, "edit_text", fake_edit)
    answers = drive(lambda: interactive_ask_user(make_round()), input_text="!edit\n\n\n")
    assert next(i for i in answers.items if i.id == "Q-1").text == "line one\nline two"


def test_interactive_gate_edit_opens_the_editor_and_uses_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fake_edit(initial: str) -> str:
        seen.append(initial)
        return "# edited artifact\n"

    monkeypatch.setattr(cli_module, "edit_text", fake_edit)
    response = drive(
        lambda: interactive_gate_io(ApprovalRequest("# original artifact\n", "concept")),
        input_text="edit\n",
    )
    assert seen == ["# original artifact\n"]
    assert response.decision == "edit" and response.edited_artifact == "# edited artifact\n"


def test_an_abandoned_gate_edit_returns_to_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    def abandon(_initial: str) -> None:
        return None

    monkeypatch.setattr(cli_module, "edit_text", abandon)
    response = drive(
        lambda: interactive_gate_io(ApprovalRequest("x", "concept")), input_text="edit\napprove\n"
    )
    assert response.decision == "approve"


def test_answers_file_supplies_each_round_in_order_and_exhaustion_is_an_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "answers.json"
    path.write_text(
        json.dumps(
            [
                {"items": [{"id": "Q-1", "decision": "answer", "text": "JWT"}]},
                {"items": []},
            ]
        ),
        encoding="utf-8",
    )
    ask = answers_file_ask_user(path)
    first = ask(make_round())
    assert first.items[0].text == "JWT"
    assert ask(make_round()).items == []
    with pytest.raises(StageError, match="exhausted"):
        ask(make_round())


def test_answers_file_must_be_a_json_list(tmp_path: Path) -> None:
    path = tmp_path / "answers.json"
    path.write_text('{"items": []}', encoding="utf-8")
    with pytest.raises(ConfigError):
        answers_file_ask_user(path)


def test_run_wires_the_answers_file_into_the_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_project(tmp_path)
    answers = tmp_path / "answers.json"
    answers.write_text(
        json.dumps([{"items": [{"id": "Q-1", "decision": "answer", "text": "JWT"}]}]),
        encoding="utf-8",
    )
    stub = StubOrchestrator(
        OrchestratorResult(completed_stages=["concept"], halted=False, halt_reason=None)
    )

    def fake_build(
        _folder: ProjectFolder, _config: HarnessConfig, _clock: Clock
    ) -> StubOrchestrator:
        return stub

    monkeypatch.setattr(cli_module, "build_orchestrator", fake_build)

    outcome = CliRunner().invoke(
        app, ["run", "--project", str(tmp_path), "--answers-file", str(answers)]
    )

    assert outcome.exit_code == 0, outcome.output
    ask: Callable[[InterviewRound], InterviewAnswers] = getattr(stub, "ask_user")  # noqa: B009
    assert ask(make_round()).items[0].text == "JWT"


def test_edit_text_returns_what_the_editor_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = "import sys\nopen(sys.argv[1], 'w', encoding='utf-8').write('typed by editor\\n')\n"
    editor = python_launcher(tmp_path, "editor", code)
    monkeypatch.setenv("VISUAL", f'"{editor}"')
    assert edit_text("initial") == "typed by editor\n"


def test_edit_text_is_none_when_the_editor_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VISUAL", "false")
    assert edit_text("initial") is None
    monkeypatch.setenv("VISUAL", str(tmp_path / "does-not-exist"))
    assert edit_text("initial") is None
