"""An interrupted interview is continued, not repeated (PBH-29)."""

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import AnswersFile
from harness.contracts import InterviewAnswers, InterviewRound
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.interview_progress import load_progress
from harness.journal import read_decisions
from harness.stages.concept import ConceptStage
from tests.fakes.fake_interview import ALL_READY_JSON, auto_answers, questions_json, readiness_json

CONCEPT = """# Concept

## Components
One service.

## Phasing
No phasing needed.
"""

BRAINSTORM = questions_json(
    assumptions=(("A-1", "low", "One database."),),
    blocking=(("Q-1", "high", "Cookies or tokens?"),),
    suggestions=(("S-1", "low", "Add an export."),),
)
REVIEW = questions_json(blocking=(("R-1", "high", "Which limit applies?"),))
NONE = questions_json()

# every model result of a run that goes through all three parts of the interview
MODEL = [
    BRAINSTORM,
    NONE,
    CONCEPT,  # concept write
    REVIEW,
    NONE,
    CONCEPT + "\nrevised once\n",
    readiness_json(data_model=False),
    NONE,  # asked after the readiness question
    CONCEPT + "\nrevised twice\n",
    ALL_READY_JSON,
]
ROUNDS = 3  # one in each part
EVENTS = len(MODEL) + ROUNDS


class Interrupted(Exception):
    pass


@dataclass
class Run:
    """A model and a user that stop after `fuse` steps."""

    fuse: int = -1
    model: list[str] = field(default_factory=lambda: list(MODEL))
    asked: list[InterviewRound] = field(default_factory=list[InterviewRound])
    calls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    notices: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])

    def step(self) -> None:
        if self.fuse == 0:
            raise Interrupted
        self.fuse -= 1

    def generate(
        self,
        prompt: str,
        files: dict[str, str],
        *,
        template_name: str = "",
        template_version: str = "",
    ) -> GenerationResult:
        self.step()
        self.calls.append((template_name, prompt))
        return GenerationResult(self.model.pop(0), TokenUsage(1, 1))

    def ask(self, interview: InterviewRound) -> InterviewAnswers:
        self.step()
        self.asked.append(interview)
        answers = auto_answers(interview)
        for item in answers.items:
            if item.decision == "answer":
                item.text = f"answer to {item.id}"
        return answers

    def concept(self, folder: ProjectFolder, **settings: object) -> None:
        stage = ConceptStage(
            folder=folder,
            max_rounds=3,
            ask_user=self.ask,
            on_notice=self.notices.append,
            on_warning=self.warnings.append,
            **settings,  # type: ignore[arg-type]
        )
        stage.run(folder, self)


def project(root: Path) -> ProjectFolder:
    folder = ProjectFolder(root)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "Mode: greenfield")
    return folder


def decisions(folder: ProjectFolder) -> list[str]:
    return [decision.resolution for decision in read_decisions(folder)]


@pytest.fixture(scope="module")
def uninterrupted(tmp_path_factory: pytest.TempPathFactory) -> tuple[Run, ProjectFolder]:
    folder = project(tmp_path_factory.mktemp("whole"))
    run = Run()
    run.concept(folder)
    assert run.model == []
    assert len(run.asked) == ROUNDS
    return run, folder


@pytest.mark.parametrize("steps", range(EVENTS))
def test_an_interview_interrupted_after_any_step_continues_where_it_was(
    tmp_path: Path, uninterrupted: tuple[Run, ProjectFolder], steps: int
) -> None:
    whole, expected = uninterrupted
    folder = project(tmp_path)
    run = Run(fuse=steps)
    with pytest.raises(Interrupted):
        run.concept(folder)
    run.fuse = -1
    run.concept(folder)

    assert run.model == []  # no finished model call was repeated
    assert run.asked == whole.asked  # no answered round was asked again
    assert run.calls == whole.calls  # the model saw the same inputs
    assert decisions(folder) == decisions(expected)
    assert (folder.spec_concept_md.read_text()) == expected.spec_concept_md.read_text()


def test_a_finished_interview_is_not_reused(tmp_path: Path) -> None:
    folder = project(tmp_path)
    Run().concept(folder)
    again = Run()
    again.concept(folder)

    assert again.model == []
    assert len(again.asked) == ROUNDS
    saved = load_progress(folder.spec_interview_json.read_text())
    assert saved is not None and saved.closed


@pytest.mark.parametrize("change", ["requirements", "instructions", "state", "phasing", "feedback"])
def test_changed_inputs_start_the_interview_again(tmp_path: Path, change: str) -> None:
    folder = project(tmp_path)
    with pytest.raises(Interrupted):
        Run(fuse=4).concept(folder)
    settings: dict[str, object] = {}
    if change == "requirements":
        folder.write_text(folder.requirements_md, "build another thing")
    elif change == "instructions":
        folder.write_text(folder.instructions_md, "use Python")
    elif change == "state":
        folder.write_text(folder.spec_project_state_md, "Mode: brownfield")
    elif change == "phasing":
        settings["phasing_policy"] = "concept_decides"
    else:
        settings["regeneration_feedback"] = "shorter"
    run = Run()
    run.concept(folder, **settings)

    assert run.model == []
    assert len(run.asked) == ROUNDS
    assert "its inputs have changed" in run.notices[0]
    assert list(folder.spec_invalidated_dir.glob("interview-*/interview.json"))


@pytest.mark.parametrize("damage", [b"{not json", b"\xff\xfe"])
def test_a_damaged_progress_file_is_moved_aside(tmp_path: Path, damage: bytes) -> None:
    folder = project(tmp_path)
    folder.spec_interview_json.parent.mkdir(parents=True, exist_ok=True)
    folder.spec_interview_json.write_bytes(damage)
    run = Run()
    run.concept(folder)

    assert run.model == []
    assert "starts again" in run.warnings[0]
    (kept,) = folder.spec_invalidated_dir.glob("interview-*/interview.json")
    assert kept.read_bytes() == damage


def test_a_concept_the_stage_refuses_is_written_again_without_asking_again(
    tmp_path: Path,
) -> None:
    folder = project(tmp_path)
    run = Run()
    run.model[8] = "# Concept\n\n## Phasing\n```yaml\nphases: nonsense\n```\n"
    with pytest.raises(StageError, match="phases"):
        run.concept(folder)
    run.model = [NONE, CONCEPT, ALL_READY_JSON]  # what followed the last answer
    asked = len(run.asked)
    run.concept(folder)

    assert run.model == []
    assert len(run.asked) == asked


def test_a_concept_that_is_still_not_ready_is_revised_again(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run = Run()
    run.model[9] = readiness_json(data_model=False)
    with pytest.raises(StageError, match="not ready"):
        run.concept(folder)
    run.model = [NONE, CONCEPT, ALL_READY_JSON]
    run.concept(folder)

    assert run.model == []
    assert len(run.asked) == ROUNDS


def test_a_refused_answer_is_not_saved(tmp_path: Path) -> None:
    folder = project(tmp_path)
    run = Run()
    stage = ConceptStage(folder=folder, max_rounds=3, ask_user=lambda _: InterviewAnswers())
    with pytest.raises(StageError, match="no valid answer"):
        stage.run(folder, run)
    run.concept(folder)

    assert run.model == []
    assert len(run.asked) == ROUNDS


def test_an_answers_file_is_counted_per_round_of_the_interview(tmp_path: Path) -> None:
    """The same command can be run again: entries of saved rounds are skipped."""
    folder = project(tmp_path)
    path = tmp_path / "answers.json"
    rounds = [
        {"items": [{"id": "Q-1", "decision": "answer", "text": "cookies"}]},
        {"items": [{"id": "R-1", "decision": "answer", "text": "ten"}]},
        {"items": [{"id": "Q-READY-1", "decision": "answer", "text": "two tables"}]},
    ]
    path.write_text(json.dumps(rounds), encoding="utf-8")

    def concept(run: Run) -> None:
        stage = ConceptStage(folder=folder, max_rounds=3, ask_user=AnswersFile(path))
        stage.run(folder, run)

    run = Run(fuse=6)  # after the second round's questions, while revising
    with pytest.raises(Interrupted):
        concept(run)
    run.fuse = -1
    concept(run)

    assert run.model == []
    assert [template for template, prompt in run.calls if "two tables" in prompt]


def test_the_saved_interview_is_a_harness_file(tmp_path: Path) -> None:
    from harness.tree import has_own_spec_folder

    folder = project(tmp_path)
    with pytest.raises(Interrupted):
        Run(fuse=1).concept(folder)

    assert folder.spec_interview_json.is_file()
    assert not has_own_spec_folder(tmp_path)


def test_an_interview_saved_by_an_earlier_version_continues(
    tmp_path: Path, uninterrupted: tuple[Run, ProjectFolder]
) -> None:
    """The stored file was written before the stage was split (PBH-111): two
    rounds answered, stopped before the readiness question."""
    whole, expected = uninterrupted
    folder = project(tmp_path)
    folder.spec_interview_json.parent.mkdir(parents=True, exist_ok=True)
    stored = Path(__file__).parent.parent / "data" / "interview_before_split.json"
    folder.spec_interview_json.write_bytes(stored.read_bytes())
    run = Run(model=MODEL[7:])

    run.concept(folder)

    assert run.model == []
    assert run.asked == whole.asked[2:]
    assert run.calls == whole.calls[7:]
    assert run.warnings == []
    assert run.notices == ["continuing the saved interview (2 round(s) answered)"]
    assert folder.spec_concept_md.read_text() == expected.spec_concept_md.read_text()
