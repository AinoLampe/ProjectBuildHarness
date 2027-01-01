"""Stage 1a — architectural concept (concept §6): bounded, structured
brainstorming; write the concept; self-review; declare phasing.

Unlike the single-call stages (guidelines, tickets), Stage 1a is an inherently
multi-step interactive process (brainstorm round(s), then concept-write, then
self-review round(s)), so one run of it renders its own sequence of named
templates via `prompts.render_prompt()`.
"""

from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

from harness.adapters.text import TextStageAdapter
from harness.contracts import (
    InterviewAnswers,
    InterviewRound,
    OpenQuestions,
    QuestionItem,
    ReadinessSelfCheck,
    render_open_questions_md,
)
from harness.core.callbacks import ignore
from harness.core.clock import Clock, SystemClock, archive_stamp
from harness.core.errors import StageError
from harness.folder import DeclaredIOGuard, ProjectFolder
from harness.interview_progress import InterviewProgress, Recorder, fingerprint, load_progress
from harness.journal import DecisionRecord, read_decisions, record_decision
from harness.phases import extract_phasing_yaml, parse_phasing, phasing_notice
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.stages.base import StageResult, declared_io_for
from harness.stages.interview import (
    LoopResult,
    answers_problem,
    load_round,
    run_bounded_resolution_loop,
    saved_round,
)
from harness.stages.requirements import parse_ambiguity_lines
from harness.stages.text_call import TextCall, rejection_feedback, with_rejection_feedback

_SINGLE_PHASING_INSTRUCTION = (
    "Everything in the requirements is in scope for this increment. Declare **no** phasing: "
    "the `## Phasing` section states that none is needed. Do not defer any requirement to a "
    "later phase or version."
)
_CONCEPT_DECIDES_PHASING_INSTRUCTION = (
    "Evaluate whether the requirements imply phasing (for example because they defer scope to "
    "a later development stage, or because a smaller first version is the sensible deliverable). "
    "If so, declare the phases and their scope in a fenced `phasing.yaml` block in the "
    "`## Phasing` section; otherwise state that no phasing is needed."
)
_FOLD_PHASES_INSTRUCTION = (
    "The concept declares phases, but this increment is single-phase: everything in the "
    "requirements is built now. Fold every phase into one scope, remove the phasing block, and "
    "state in `## Phasing` that no phasing is needed. Do not drop any requirement."
)


@contextmanager
def _redo_on_failure(recorder: Recorder) -> Generator[None]:
    """A result the stage cannot use is not replayed by the next run."""
    try:
        yield
    except StageError:
        recorder.forget_model_calls_since_last_answer()
        raise


_DRAFT_NOTE = (
    "The concept below is a user-supplied draft, not something to rewrite from scratch: keep "
    "its structure, wording and decisions, and fold the resolutions into it with the smallest "
    "edits that make it consistent and complete."
)
_NO_DRAFT = "(none — there is no user-supplied draft concept)"


@dataclass(frozen=True)
class _Inputs:
    """What the stage reads before its first question."""

    requirements: str
    original_requirements: str
    instructions: str
    project_state: str
    draft_text: str | None


@dataclass
class ConceptStage:
    folder: ProjectFolder
    max_rounds: int
    ask_user: Callable[[InterviewRound], InterviewAnswers]
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    regeneration_feedback: str | None = None
    phasing_policy: str = "single"
    clock: Clock | None = None
    # a user-supplied draft concept (R1): interviewed and revised, not rewritten
    concept_draft: Path | None = None
    on_warning: Callable[[str], None] = ignore
    on_notice: Callable[[str], None] = ignore
    # decisions of this interview that an earlier run has already recorded
    _recorded: Counter[str] = field(default_factory=Counter[str], init=False, repr=False)

    @property
    def inputs(self) -> list[Path]:
        declared = [
            self.folder.requirements_md,
            self.folder.spec_requirements_normalised_md,
            self.folder.instructions_md,
            self.folder.spec_project_state_md,
            self.folder.spec_interview_json,
        ]
        return [*declared, self.concept_draft] if self.concept_draft is not None else declared

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.spec_concept_md,
            self.folder.spec_open_questions_md,
            self.folder.spec_phasing_yaml,
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
            self.folder.spec_interview_json,
        ]

    def phasing_instruction(self) -> str:
        if self.phasing_policy == "single":
            return _SINGLE_PHASING_INSTRUCTION
        return _CONCEPT_DECIDES_PHASING_INSTRUCTION

    def render(self, name: str, variables: dict[str, str]) -> str:
        return render_prompt(name, self.prompt_version, variables, template_dir=self.template_dir)

    def text_call(self, adapter: TextStageAdapter) -> TextCall:
        return TextCall(adapter, self.prompt_version, self.template_dir)

    def record(self, text: str) -> None:
        if self._recorded[text] > 0:
            self._recorded[text] -= 1
            return
        clock = self.clock or SystemClock()
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=clock.now(),
                ticket=None,
                conflict="interview item decision",
                resolution=text,
                reasoning="the user's decision during the Stage 1a interview (T-630)",
            ),
        )

    def _resume(self, guard: DeclaredIOGuard, inputs: dict[str, str]) -> Recorder:
        """The saved steps of an interrupted interview over the same inputs,
        or a new, empty record."""
        path = self.folder.spec_interview_json
        key = fingerprint(inputs)
        clock = self.clock or SystemClock()
        problem: str | None = None
        saved: InterviewProgress | None = None
        try:
            saved = load_progress(guard.read_text(path, required=False))
        except ValueError as exc:  # also a file that is not UTF-8 text
            problem = str(exc)
        if saved is not None and not saved.closed and saved.inputs != key:
            problem = "its inputs have changed"
        if problem is not None:
            target = self._set_progress_aside(path, clock)
            tell = self.on_notice if saved is not None else self.on_warning
            tell(
                f"the saved interview cannot be continued ({problem}), so it starts again; "
                f"it was moved to {target}"
            )
        if problem is None and saved is not None and not saved.closed:
            done = sum(step.kind == "answers" for step in saved.steps)
            if saved.steps:
                self.on_notice(f"continuing the saved interview ({done} round(s) answered)")
            progress = saved
        else:
            progress = InterviewProgress(
                inputs=key,
                started=clock.now(),
                decisions_before=len(read_decisions(self.folder)),
            )
        own = read_decisions(self.folder)[progress.decisions_before :]
        self._recorded = Counter(decision.resolution for decision in own)
        return Recorder(guard, path, progress)

    def _set_progress_aside(self, path: Path, clock: Clock) -> str:
        version = f"interview-{archive_stamp(clock.now(), microseconds=True)}"
        target = self.folder.spec_invalidated_dir / version / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        path.replace(target)
        return target.relative_to(self.folder.root).as_posix()

    def run(self, folder: ProjectFolder, adapter: TextStageAdapter) -> StageResult:
        guard = declared_io_for(self, folder)
        inputs = self._read_inputs(folder, guard)
        recorder = self._resume(guard, self._fingerprinted(inputs))
        return _ConceptRun(self, guard, adapter, recorder, inputs).execute(folder)

    def _read_inputs(self, folder: ProjectFolder, guard: DeclaredIOGuard) -> _Inputs:
        original_requirements = guard.read_text(folder.requirements_md) or ""
        # the normalised form (T-680) feeds the prompts; a project without one
        # (a pre-T-680 spec) falls back to the original text
        requirements = (
            guard.read_text(folder.spec_requirements_normalised_md, required=False)
            or original_requirements
        )
        return _Inputs(
            requirements=requirements,
            original_requirements=original_requirements,
            instructions=guard.read_text(folder.instructions_md, required=False) or "",
            project_state=guard.read_text(folder.spec_project_state_md) or "",
            draft_text=guard.read_text(self.concept_draft) if self.concept_draft else None,
        )

    def _fingerprinted(self, inputs: _Inputs) -> dict[str, str]:
        """What a saved interview must have been about to be continued."""
        return {
            "requirements": inputs.requirements,
            "original_requirements": inputs.original_requirements,
            "instructions": inputs.instructions,
            "draft_concept": inputs.draft_text or "",
            "project_state": inputs.project_state,
            "prompt_version": self.prompt_version,
            "max_rounds": str(self.max_rounds),
            "phasing": self.phasing_policy,
            "feedback": self.regeneration_feedback or "",
        }


@dataclass
class _ConceptRun:
    """One run of the stage: what its model calls and interviews work with."""

    stage: ConceptStage
    guard: DeclaredIOGuard
    adapter: TextStageAdapter
    recorder: Recorder
    inputs: _Inputs

    def execute(self, folder: ProjectFolder) -> StageResult:
        """Brainstorm, write, self-review, make ready, declare the phases."""
        stage = self.stage
        if stage.concept_draft is not None:
            stage.record(
                f"a user-supplied draft concept ({stage.concept_draft.name}) is interviewed and "
                "revised instead of writing a concept from scratch"
            )
        brainstorm = self._interview(self._brainstorm_questions, stage.max_rounds)
        self.guard.write_text(
            folder.spec_open_questions_md, render_open_questions_md(brainstorm.questions)
        )
        concept_text = self._first_concept(_resolutions_of(brainstorm))
        concept_text, rounds_asked = self._self_reviewed(concept_text)
        concept_text = self._ensure_ready(
            concept_text, stage.max_rounds - rounds_asked, brainstorm.questions
        )
        concept_text, phasing_yaml = self._phased(concept_text)
        self.guard.write_text(folder.spec_concept_md, concept_text)
        self.guard.write_text(folder.spec_phasing_yaml, phasing_yaml)
        self.recorder.close()
        return StageResult(
            outputs_written=[
                folder.spec_open_questions_md,
                folder.spec_concept_md,
                folder.spec_phasing_yaml,
            ]
        )

    # -- the interview ---------------------------------------------------------

    def _interview(
        self,
        generate_questions: Callable[[str], OpenQuestions],
        max_rounds: int,
        *,
        first_round: OpenQuestions | None = None,
        part: str = "first",
    ) -> LoopResult:
        return run_bounded_resolution_loop(
            generate_questions=generate_questions,
            ask_user=self._ask_user,
            max_rounds=max_rounds,
            on_decision=self.stage.record,
            first_round=first_round,
            part=part,
        )

    def _ask_user(self, interview: InterviewRound) -> InterviewAnswers:
        def produce() -> InterviewAnswers:
            answers = self.stage.ask_user(interview)
            # an answer the interview refuses is not saved
            if problem := answers_problem(interview, answers):
                raise StageError(problem)
            return answers

        return self.recorder.step(
            "answers",
            "round",
            produce,
            dump=lambda answers: saved_round(interview, answers),
            load=lambda text: load_round(text)[1],
            # scripted answers are counted per round, also the saved ones
            replayed=getattr(self.stage.ask_user, "replayed", None),
        )

    # -- model calls -------------------------------------------------------------

    def _structured[T: BaseModel](
        self, template: str, prompt: str, files: dict[str, str], contract: type[T]
    ) -> T:
        return self.recorder.step(
            "model",
            template,
            lambda: self.stage.text_call(self.adapter).structured(
                template, prompt, files, contract
            ),
            dump=contract.model_dump_json,
            load=contract.model_validate_json,
        )

    def _text_step(self, template: str, prompt: str, files: dict[str, str]) -> str:
        return self.recorder.step(
            "model",
            template,
            lambda: (
                self.adapter.generate(
                    prompt,
                    files,
                    template_name=template,
                    template_version=self.stage.prompt_version,
                ).text
            ),
            dump=str,
            load=str,
        )

    def _brainstorm_questions(self, transcript: str) -> OpenQuestions:
        inputs = self.inputs
        flagged = parse_ambiguity_lines(inputs.requirements)
        prompt = self.stage.render(
            "brainstorm",
            {
                "requirements": inputs.requirements,
                "flagged_ambiguities": "\n".join(f"- {line}" for line in flagged)
                or "(none flagged)",
                "instructions": inputs.instructions,
                "qa_transcript": transcript or "(none yet — this is the first round)",
                "project_state": inputs.project_state,
                "draft_concept": inputs.draft_text or _NO_DRAFT,
            },
        )
        files = {
            "requirements-normalised.md": inputs.requirements,
            "requirements.md": inputs.original_requirements,
            "instructions.md": inputs.instructions,
            "project-state.md": inputs.project_state,
        }
        if inputs.draft_text is not None:
            files["draft-concept.md"] = inputs.draft_text
        return self._structured("brainstorm", prompt, files, OpenQuestions)

    # -- the concept -------------------------------------------------------------

    def _first_concept(self, resolved: list[str]) -> str:
        """The user's draft revised by the resolutions, or a new concept."""
        inputs, feedback = self.inputs, self.stage.regeneration_feedback
        if inputs.draft_text is not None:
            changes = list(resolved)
            if feedback is not None:
                changes.append(rejection_feedback(feedback))
            if not changes:
                return inputs.draft_text
            return self._revise(inputs.draft_text, changes, drafted=True)
        original = (
            inputs.original_requirements
            if inputs.requirements != inputs.original_requirements
            else "(there is no separate normalised form: the text above is the original)"
        )
        prompt = self.stage.render(
            "concept_write",
            {
                "requirements": inputs.requirements,
                "original_requirements": original,
                "resolved_questions": "\n\n".join(resolved) or "none",
                "project_state": inputs.project_state,
                "phasing_instruction": self.stage.phasing_instruction(),
            },
        )
        files = {
            "requirements-normalised.md": inputs.requirements,
            "requirements.md": inputs.original_requirements,
            "project-state.md": inputs.project_state,
        }
        return self._text_step("concept_write", with_rejection_feedback(prompt, feedback), files)

    def _revise(self, concept_text: str, resolutions: list[str], *, drafted: bool) -> str:
        prompt = self.stage.render(
            "concept_revise",
            {
                "concept": concept_text,
                "resolutions": "\n\n".join(resolutions),
                "draft_note": _DRAFT_NOTE if drafted else "",
            },
        )
        return self._text_step("concept_revise", prompt, {"concept.md": concept_text})

    def _self_review_of(self, concept_text: str) -> Callable[[str], OpenQuestions]:
        """The question generator of the self-review of `concept_text`."""

        def generate(transcript: str) -> OpenQuestions:
            prompt = self.stage.render(
                "concept_self_review",
                {
                    "concept": concept_text,
                    "qa_transcript": transcript or "(none yet — this is the first round)",
                    "project_state": self.inputs.project_state,
                },
            )
            files = {"concept.md": concept_text, "project-state.md": self.inputs.project_state}
            return self._structured("concept_self_review", prompt, files, OpenQuestions)

        return generate

    def _self_reviewed(self, concept_text: str) -> tuple[str, int]:
        """The concept after its self-review, and the rounds that asked."""
        review = self._interview(
            self._self_review_of(concept_text), self.stage.max_rounds, part="self_review"
        )
        if not review.resolutions:
            return concept_text, review.rounds_asked
        # One extra generate call folds the resolved feedback into a coherent
        # revised concept (T-350), via a dedicated template (T-550) instead of
        # reusing concept_self_review with a manual instruction appended.
        revised = self._revise(
            concept_text, review.resolutions, drafted=self.inputs.draft_text is not None
        )
        return revised, review.rounds_asked

    # -- readiness and phasing -----------------------------------------------

    def _readiness_check(self, concept_text: str) -> ReadinessSelfCheck:
        prompt = self.stage.render(
            "concept_readiness",
            {"concept": concept_text, "phasing_instruction": self.stage.phasing_instruction()},
        )
        return self._structured(
            "concept_readiness", prompt, {"concept.md": concept_text}, ReadinessSelfCheck
        )

    def _missing_items(self, concept_text: str) -> list[str]:
        check = self._readiness_check(concept_text)
        # nothing to decide about phasing in a single-phase project, and a
        # concept that leaves it open is built in one go (PBH-86)
        if self.stage.phasing_policy == "single" or phasing_notice(concept_text):
            check = check.model_copy(update={"phasing_decision": True})
        return check.missing_items()

    def _ensure_ready(
        self, concept_text: str, rounds_left: int, open_questions: OpenQuestions
    ) -> str:
        """The model's structured readiness self-assessment (concept §6.4,
        T-720). A missing item becomes a blocking question in the *same*
        bounded interview — the round cap is shared, not reset — followed by
        a revision and one final check; still missing raises. At most two
        readiness calls per run."""
        missing = self._missing_items(concept_text)
        if not missing:
            return concept_text
        if rounds_left <= 0:
            self.recorder.forget_model_calls_since_last_answer()
            raise StageError(
                f"concept is not ready: missing {missing}; the brainstorm round cap "
                f"({self.stage.max_rounds}) is already used up"
            )
        readiness_questions = _readiness_questions(missing)
        # the self-review that the questions continue is about the text as it is
        loop = self._interview(
            self._self_review_of(concept_text),
            rounds_left,
            first_round=readiness_questions,
            part="readiness",
        )
        self.guard.write_text(
            self.stage.folder.spec_open_questions_md,
            render_open_questions_md(
                open_questions.model_copy(
                    update={"blocking": [*open_questions.blocking, *readiness_questions.blocking]}
                )
            ),
        )
        concept_text = self._revise(
            concept_text, loop.resolutions, drafted=self.inputs.draft_text is not None
        )
        still_missing = self._missing_items(concept_text)
        if still_missing:
            self.recorder.forget_model_calls_since_last_answer()
            raise StageError(f"concept is not ready: missing {still_missing}")
        return concept_text

    def _phased(self, concept_text: str) -> tuple[str, str]:
        """The concept and its phasing block, as the project's policy allows."""
        with _redo_on_failure(self.recorder):
            phasing_yaml = extract_phasing_yaml(concept_text)
            if (
                self.stage.phasing_policy == "single"
                and parse_phasing(phasing_yaml).declares_phases
            ):
                # one bounded re-ask folding the phases away (T-620)
                concept_text = self._revise(concept_text, [_FOLD_PHASES_INSTRUCTION], drafted=False)
                phasing_yaml = extract_phasing_yaml(concept_text)
                if parse_phasing(phasing_yaml).declares_phases:
                    raise StageError(
                        "the concept still declares phases although implementation.phasing is "
                        "'single' — everything in the requirements is in scope now (concept §6.3)"
                    )
        return concept_text, phasing_yaml


def _resolutions_of(brainstorm: LoopResult) -> list[str]:
    """What the brainstorm settled, and the assumptions still in force."""
    resolved = list(brainstorm.resolutions)
    in_force = [
        a for a in brainstorm.questions.assumptions if a.id not in brainstorm.rejected_assumptions
    ]
    if in_force:
        resolved.append(
            "Assumptions in force (proceeding unless corrected):\n"
            + "\n".join(f"- [{a.id}] {a.text}" for a in in_force)
        )
    return resolved


def _readiness_questions(missing: list[str]) -> OpenQuestions:
    return OpenQuestions(
        blocking=[
            QuestionItem(
                id=f"Q-READY-{index}",
                severity="high",
                text=(
                    f"The concept does not specify its {item}. What should it say "
                    "(or should this be deferred)?"
                ),
            )
            for index, item in enumerate(missing, start=1)
        ]
    )
