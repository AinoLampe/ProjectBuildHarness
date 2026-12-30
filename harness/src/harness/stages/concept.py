"""Stage 1a — architectural concept (concept §6): bounded, structured
brainstorming; write the concept; self-review; declare phasing.

`run()` ignores the orchestrator-supplied `rendered_prompt` for the bulk of
its work — unlike the single-call stages (guidelines, tickets), Stage 1a is
an inherently multi-step interactive process (brainstorm round(s), then
concept-write, then self-review round(s)), so it renders its own sequence of
named templates internally via `prompts.render_prompt()`.
"""

import json
import re
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import yaml

from harness.adapters.text import TextStageAdapter
from harness.contracts import (
    InterviewAnswers,
    InterviewRound,
    OpenQuestions,
    QuestionItem,
    ReadinessSelfCheck,
    is_folder_name,
    parse_structured,
    render_open_questions_md,
)
from harness.core.clock import Clock, SystemClock
from harness.core.errors import StageError
from harness.folder import DeclaredIOGuard, ProjectFolder
from harness.interview_progress import InterviewProgress, Recorder, fingerprint, load_progress
from harness.journal import DecisionRecord, read_decisions, record_decision
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.stages.base import StageResult, declared_io_for
from harness.stages.requirements import parse_ambiguity_lines

# the heading may carry a number and simple formatting: `## 11. **Phasing**`
_PHASING_SECTION_RE = re.compile(
    r"^[ \t]*#{2,}[ \t]*(?:[*_`]+[ \t]*)?(?:\d+(?:\.\d+)*[ \t]*[.):\-–—]?[ \t]*)?(?:[*_`]+[ \t]*)?"
    r"phasing(.*?)(?=\n##\s|\Z)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
# a phase list that is not in a fenced YAML block: a block with a mistake
_BARE_PHASES_RE = re.compile(r"^[ \t]*phases[ \t]*:(?![ \t]*\[[ \t]*\])", re.MULTILINE)
_NO_PHASES_YAML = "phases: []\nstop_after_active_phase: false\n"
_PHASING_NOTICE = (
    "the concept does not say whether the project is built in phases, so it is built in one go; "
    "if you want phases, reject the concept and say so"
)
_YAML_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL)
_NO_PHASING_PHRASES = ("no phasing", "none needed", "phasing is not")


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


def _declares_phases(phasing_yaml: str) -> bool:
    loaded: object = yaml.safe_load(phasing_yaml) or {}
    if not isinstance(loaded, dict):
        return False
    return bool(cast("dict[str, object]", loaded).get("phases"))


def _validate_phasing_structure(value: object) -> None:
    if not isinstance(value, dict) or "phases" not in value:
        raise StageError("phasing.yaml block is malformed: missing 'phases'")
    parsed = cast("dict[str, object]", value)
    raw_phases = parsed["phases"]
    if not isinstance(raw_phases, list):
        raise StageError("phasing.yaml 'phases' must be a list")
    phases = cast("list[object]", raw_phases)
    if not phases:
        return
    for phase in phases:
        name = cast("dict[str, object]", phase).get("id") if isinstance(phase, dict) else None
        if name is not None and not is_folder_name(str(name)):
            raise StageError(f"phasing.yaml: the phase id {name!r} cannot name a directory")
    active_count = sum(
        1
        for p in phases
        if isinstance(p, dict) and cast("dict[str, object]", p).get("active") is True
    )
    if active_count != 1:
        raise StageError(
            f"phasing.yaml must mark exactly one phase active when phases are declared, "
            f"found {active_count}"
        )
    if "stop_after_active_phase" not in parsed:
        raise StageError("phasing.yaml must set 'stop_after_active_phase' when phases are declared")


def _is_phase_list(yaml_text: str) -> bool:
    try:
        loaded: object = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return False
    if not isinstance(loaded, dict):
        return False
    phases = cast("dict[str, object]", loaded).get("phases")
    return isinstance(phases, list) and any(
        isinstance(phase, dict) and "active" in phase for phase in cast("list[object]", phases)
    )


def _phasing_section(concept_md: str) -> str | None:
    """The text of the concept's Phasing section, the one with a YAML block
    if there are several. Without such a section, a phase list under some other
    heading, so that declared phases are not dropped unnoticed; else `None`."""
    sections = [match.group(1) for match in _PHASING_SECTION_RE.finditer(concept_md)]
    with_block = [section for section in sections if _YAML_FENCE_RE.search(section)]
    if with_block or sections:
        return (with_block or sections)[0]
    elsewhere = _YAML_FENCE_RE.finditer(concept_md)
    return next((m.group(0) for m in elsewhere if _is_phase_list(m.group(1))), None)


def _says_no_phasing(section: str) -> bool:
    return any(phrase in section.lower() for phrase in _NO_PHASING_PHRASES)


def extract_phasing_yaml(concept_md: str) -> str:
    """The `phasing.yaml` content of the concept's Phasing section (concept
    §6.3): its fenced YAML block. A concept without the section, or whose
    section declares no phases, has no phases (PBH-86)."""
    section = _phasing_section(concept_md)
    if section is None:
        return _NO_PHASES_YAML

    fence_match = _YAML_FENCE_RE.search(section)
    if fence_match is not None:
        yaml_text = fence_match.group(1).strip() + "\n"
        _validate_phasing_structure(yaml.safe_load(yaml_text))
        return yaml_text

    if not _says_no_phasing(section) and _BARE_PHASES_RE.search(section):
        raise StageError("concept.md's Phasing section lists phases outside a fenced ```yaml block")
    return _NO_PHASES_YAML


def phasing_notice(concept_md: str) -> str | None:
    """What to tell the user about a concept that leaves phasing open."""
    section = _phasing_section(concept_md)
    if section is not None and (_YAML_FENCE_RE.search(section) or _says_no_phasing(section)):
        return None
    return _PHASING_NOTICE


def check_phasing(folder: ProjectFolder, concept: str, policy: str) -> str | None:
    """The `phasing.yaml` content that `concept` asks for, checked before the
    concept is written; `None` when it says nothing and nothing is phased."""
    section = _phasing_section(concept)
    silent = section is None or not (_YAML_FENCE_RE.search(section) or _says_no_phasing(section))
    if silent:
        current = folder.read_text(folder.spec_phasing_yaml, required=False) or ""
        if _declares_phases(current):
            lost = "'## Phasing' section" if section is None else "phasing.yaml block"
            raise StageError(f"the concept has lost its {lost} (concept §6.3)")
    if section is None:
        return None
    try:
        derived = extract_phasing_yaml(concept)
    except yaml.YAMLError as exc:
        raise StageError(f"the Phasing section is not valid YAML: {exc}") from exc
    if policy == "single" and _declares_phases(derived):
        raise StageError("the concept declares phases although implementation.phasing is 'single'")
    return derived


def sync_phasing(folder: ProjectFolder, policy: str) -> None:
    """Keep `phasing.yaml` in line with a newly approved concept (PBH-47).
    The phase activated with `harness phase` stays active."""
    concept = folder.read_text(folder.spec_concept_md, required=False) or ""
    derived = check_phasing(folder, concept, policy)
    if derived is None:
        return
    current = folder.read_text(folder.spec_phasing_yaml, required=False) or ""
    new = cast("dict[str, object]", yaml.safe_load(derived) or {})
    old = cast("dict[str, object]", yaml.safe_load(current) or {})
    active = next((p.get("id") for p in _phase_list(old) if p.get("active") is True), None)
    phases = _phase_list(new)
    if any(p.get("id") == active for p in phases):
        for phase in phases:
            phase["active"] = phase.get("id") == active
    if new != old:
        folder.write_text(folder.spec_phasing_yaml, yaml.safe_dump(new, sort_keys=False))


def _phase_list(phasing: dict[str, object]) -> list[dict[str, object]]:
    return cast("list[dict[str, object]]", phasing.get("phases") or [])


def _ignore_decision(_text: str) -> None:
    return None


def _ignore_message(_text: str) -> None:
    return None


@contextmanager
def _redo_on_failure(recorder: Recorder) -> Generator[None]:
    """A result the stage cannot use is not replayed by the next run."""
    try:
        yield
    except StageError:
        recorder.forget_model_calls_since_last_answer()
        raise


@dataclass(frozen=True)
class LoopResult:
    """What a bounded interview produced: the last round's questions, one
    resolution text per round (Q/A pairs, accepted suggestions, corrections,
    plus a documented-assumptions entry on exhaustion), and the ids of
    assumptions no longer in force (rejected or corrected)."""

    questions: OpenQuestions
    resolutions: list[str]
    rejected_assumptions: frozenset[str]
    # rounds in which the user was actually asked (the shared cap, T-720)
    rounds_asked: int = 0


def _need_answer(item: QuestionItem, decision: str | None) -> StageError:
    return StageError(
        f"no valid answer for blocking item {item.id} ({item.text!r}): got "
        f"{decision or 'nothing'}; a blocking question needs an `answer` with text or `defer`"
    )


def _apply_answers(
    questions: OpenQuestions,
    answers: InterviewAnswers,
    on_decision: Callable[[str], None],
) -> tuple[list[str], list[QuestionItem], set[str], list[str]]:
    """Route each item's decision. Returns `(resolution lines, assumptions
    promoted to blocking questions for the next round, assumption ids no
    longer in force, answer lines for the transcript)`."""
    known = {i.id for i in (*questions.assumptions, *questions.blocking, *questions.suggestions)}
    unknown = sorted({d.id for d in answers.items} - known)
    if unknown:
        raise StageError(f"answers address unknown interview item id(s): {unknown}")
    by_id = {d.id: d for d in answers.items}
    lines: list[str] = []
    transcript: list[str] = []
    promoted: list[QuestionItem] = []
    out_of_force: set[str] = set()

    for item in questions.blocking:
        d = by_id.get(item.id)
        if d is None or d.decision not in ("answer", "defer"):
            raise _need_answer(item, d.decision if d else None)
        if d.decision == "defer":
            lines.append(f"Q: {item.text}\nA: (deferred to a later increment)")
            transcript.append(f"- {item.id}: deferred to a later increment")
            on_decision(f"question {item.id} deferred to a later increment: {item.text}")
            continue
        if not d.text.strip():
            raise _need_answer(item, "an empty answer")
        lines.append(f"Q: {item.text}\nA: {d.text}")
        transcript.append(f"- {item.id}: {d.text}")

    for item in questions.assumptions:
        d = by_id.get(item.id)
        decision = d.decision if d else "accept"
        if decision == "reject":
            out_of_force.add(item.id)
            promoted.append(
                QuestionItem(
                    id=f"Q-{item.id}",
                    severity=item.severity,
                    text=(
                        f'The assumption "{item.text}" ({item.id}) was rejected by the user — '
                        "what should hold instead?"
                    ),
                )
            )
            lines.append(f"Assumption {item.id} rejected by the user: {item.text}")
            transcript.append(
                f"- {item.id}: REJECTED — it is now the blocking question Q-{item.id}"
            )
            on_decision(f"assumption {item.id} rejected: {item.text}")
        elif decision == "answer" and d is not None and d.text.strip():
            out_of_force.add(item.id)
            lines.append(f"Assumption {item.id} corrected: {item.text} -> {d.text}")
            transcript.append(f"- {item.id}: corrected to: {d.text}")
        elif decision == "defer":
            transcript.append(f"- {item.id}: deferred to a later increment")
            on_decision(f"assumption {item.id} deferred to a later increment: {item.text}")
        else:
            transcript.append(f"- {item.id}: accepted")

    for item in questions.suggestions:
        d = by_id.get(item.id)
        if d is None:
            continue
        if d.decision == "accept":
            lines.append(f"Accepted suggestion {item.id}: {item.text}")
            transcript.append(f"- {item.id}: accepted")
            on_decision(f"suggestion {item.id} accepted: {item.text}")
        elif d.decision == "reject":
            transcript.append(f"- {item.id}: rejected")
            on_decision(f"suggestion {item.id} rejected: {item.text}")
        elif d.decision == "defer":
            transcript.append(f"- {item.id}: deferred to a later increment")
            on_decision(f"suggestion {item.id} deferred to a later increment: {item.text}")
    return lines, promoted, out_of_force, transcript


def saved_round(interview: InterviewRound, answers: InterviewAnswers) -> str:
    """An answered round as `spec/interview.json` keeps it, so that it can be
    shown again."""
    return json.dumps(
        {"asked": interview.model_dump(mode="json"), "answers": answers.model_dump(mode="json")}
    )


def load_round(text: str) -> tuple[InterviewRound, InterviewAnswers]:
    saved: object = json.loads(text)
    if not isinstance(saved, dict):
        raise ValueError("not a saved round")
    parts = cast("dict[str, object]", saved)
    return (
        InterviewRound.model_validate(parts.get("asked")),
        InterviewAnswers.model_validate(parts.get("answers")),
    )


def answers_problem(interview: OpenQuestions, answers: InterviewAnswers) -> str | None:
    """Why the interview would refuse `answers`, or `None`."""
    try:
        _apply_answers(interview, answers, _ignore_decision)
    except StageError as exc:
        return str(exc)
    return None


def run_bounded_resolution_loop(
    *,
    generate_questions: Callable[[str], OpenQuestions],
    ask_user: Callable[[InterviewRound], InterviewAnswers],
    max_rounds: int,
    on_decision: Callable[[str], None] | None = None,
    first_round: OpenQuestions | None = None,
    part: str = "first",
) -> LoopResult:
    """Repeatedly generate structured questions and resolve the items via
    `ask_user`, until no blocking item remains or `max_rounds` is exhausted
    — in which case explicit assumptions are recorded instead, guaranteeing
    termination (concept §6.1).

    `generate_questions` receives the accumulated transcript of prior
    rounds' questions and answers (empty string on the first round) so the
    model actually incorporates the user's answers (T-350). The user gets
    exactly `max_rounds` answer opportunities before exhaustion. An
    assumption the user rejects becomes a blocking question of the next
    round (T-630); the harness carries it even if the model does not.
    `first_round` supplies the first round's questions without a model call
    (readiness gaps, T-720)."""
    decide: Callable[[str], None] = on_decision or _ignore_decision
    resolutions: list[str] = []
    transcript = ""
    questions = OpenQuestions()
    blocking: list[QuestionItem] = []
    promoted: list[QuestionItem] = []
    rejected: set[str] = set()
    asked = 0

    for round_number in range(1, max_rounds + 1):
        questions = (
            first_round
            if round_number == 1 and first_round is not None
            else generate_questions(transcript)
        )
        present = {
            i.id for i in (*questions.assumptions, *questions.blocking, *questions.suggestions)
        }
        carried = [p for p in promoted if p.id not in present]
        blocking = [*questions.blocking, *carried]
        questions = questions.model_copy(update={"blocking": blocking})
        promoted = []
        if not blocking:
            return LoopResult(questions, resolutions, frozenset(rejected), asked)

        asked += 1
        answers = ask_user(InterviewRound(**questions.model_dump(), round=round_number, part=part))
        lines, promoted, out_of_force, answer_lines = _apply_answers(questions, answers, decide)
        rejected |= out_of_force
        resolutions.append("\n".join(lines) or "(no further resolutions this round)")
        transcript += (
            f"\n\n## Round {round_number}\nQuestions:\n{render_open_questions_md(questions)}"
            "\n\nAnswers:\n" + "\n".join(answer_lines)
        )

    unresolved = [*blocking, *promoted]
    assumptions = "\n".join(f"- {item.text}" for item in unresolved)
    resolutions.append(f"Assumptions recorded after exhausting brainstorm rounds:\n{assumptions}")
    return LoopResult(questions, resolutions, frozenset(rejected), asked)


_DRAFT_NOTE = (
    "The concept below is a user-supplied draft, not something to rewrite from scratch: keep "
    "its structure, wording and decisions, and fold the resolutions into it with the smallest "
    "edits that make it consistent and complete."
)
_NO_DRAFT = "(none — there is no user-supplied draft concept)"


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
    on_warning: Callable[[str], None] = _ignore_message
    on_notice: Callable[[str], None] = _ignore_message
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

    def _phasing_instruction(self) -> str:
        if self.phasing_policy == "single":
            return _SINGLE_PHASING_INSTRUCTION
        return _CONCEPT_DECIDES_PHASING_INSTRUCTION

    def _render(self, name: str, variables: dict[str, str]) -> str:
        return render_prompt(name, self.prompt_version, variables, template_dir=self.template_dir)

    def _record(self, text: str) -> None:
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
        version = f"interview-{clock.now().strftime('%Y%m%dT%H%M%S%fZ')}"
        target = self.folder.spec_invalidated_dir / version / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        path.replace(target)
        return target.relative_to(self.folder.root).as_posix()

    def run(
        self, folder: ProjectFolder, adapter: TextStageAdapter, rendered_prompt: str
    ) -> StageResult:
        guard = declared_io_for(self, folder)
        original_requirements = guard.read_text(folder.requirements_md) or ""
        # the normalised form (T-680) feeds the prompts; a project without one
        # (a pre-T-680 spec) falls back to the original text
        requirements = (
            guard.read_text(folder.spec_requirements_normalised_md, required=False)
            or original_requirements
        )
        flagged = parse_ambiguity_lines(requirements)
        instructions = guard.read_text(folder.instructions_md, required=False) or ""
        project_state = guard.read_text(folder.spec_project_state_md) or ""
        draft_text = guard.read_text(self.concept_draft) if self.concept_draft else None
        recorder = self._resume(
            guard,
            {
                "requirements": requirements,
                "original_requirements": original_requirements,
                "instructions": instructions,
                "draft_concept": draft_text or "",
                "project_state": project_state,
                "prompt_version": self.prompt_version,
                "max_rounds": str(self.max_rounds),
                "phasing": self.phasing_policy,
                "feedback": self.regeneration_feedback or "",
            },
        )

        def ask_user(interview: InterviewRound) -> InterviewAnswers:
            def produce() -> InterviewAnswers:
                answers = self.ask_user(interview)
                # an answer the interview refuses is not saved
                if problem := answers_problem(interview, answers):
                    raise StageError(problem)
                return answers

            return recorder.step(
                "answers",
                "round",
                produce,
                dump=lambda answers: saved_round(interview, answers),
                load=lambda text: load_round(text)[1],
                # scripted answers are counted per round, also the saved ones
                replayed=getattr(self.ask_user, "replayed", None),
            )

        if self.concept_draft is not None:
            self._record(
                f"a user-supplied draft concept ({self.concept_draft.name}) is interviewed and "
                "revised instead of writing a concept from scratch"
            )
        resolved: list[str] = []

        def structured(prompt: str, files: dict[str, str], template: str) -> OpenQuestions:
            def call(text: str) -> str:
                return adapter.generate(
                    text, files, template_name=template, template_version=self.prompt_version
                ).text

            return recorder.step(
                "model",
                template,
                lambda: parse_structured(call(prompt), OpenQuestions, re_ask=call, task=prompt),
                dump=OpenQuestions.model_dump_json,
                load=OpenQuestions.model_validate_json,
            )

        def generate_brainstorm_questions(transcript: str) -> OpenQuestions:
            prompt = self._render(
                "brainstorm",
                {
                    "requirements": requirements,
                    "flagged_ambiguities": "\n".join(f"- {line}" for line in flagged)
                    or "(none flagged)",
                    "instructions": instructions,
                    "qa_transcript": transcript or "(none yet — this is the first round)",
                    "project_state": project_state,
                    "draft_concept": draft_text or _NO_DRAFT,
                },
            )
            files = {
                "requirements-normalised.md": requirements,
                "requirements.md": original_requirements,
                "instructions.md": instructions,
                "project-state.md": project_state,
            }
            if draft_text is not None:
                files["draft-concept.md"] = draft_text
            return structured(prompt, files, "brainstorm")

        brainstorm = run_bounded_resolution_loop(
            generate_questions=generate_brainstorm_questions,
            ask_user=ask_user,
            max_rounds=self.max_rounds,
            on_decision=self._record,
        )
        resolved.extend(brainstorm.resolutions)
        in_force = [
            a
            for a in brainstorm.questions.assumptions
            if a.id not in brainstorm.rejected_assumptions
        ]
        if in_force:
            resolved.append(
                "Assumptions in force (proceeding unless corrected):\n"
                + "\n".join(f"- [{a.id}] {a.text}" for a in in_force)
            )
        guard.write_text(
            folder.spec_open_questions_md, render_open_questions_md(brainstorm.questions)
        )

        if draft_text is not None:
            concept_text = draft_text
            changes = list(resolved)
            if self.regeneration_feedback is not None:
                changes.append(
                    "Human feedback from a rejected prior attempt — address it:\n"
                    f"{self.regeneration_feedback}"
                )
            if changes:
                concept_text = self._revise(recorder, adapter, concept_text, changes, draft_text)
        else:
            concept_prompt = self._render(
                "concept_write",
                {
                    "requirements": requirements,
                    "original_requirements": original_requirements
                    if requirements != original_requirements
                    else "(there is no separate normalised form: the text above is the original)",
                    "resolved_questions": "\n\n".join(resolved) or "none",
                    "project_state": project_state,
                    "phasing_instruction": self._phasing_instruction(),
                },
            )
            if self.regeneration_feedback is not None:
                concept_prompt += (
                    "\n\n## Human feedback from a rejected prior attempt — address it:\n"
                    f"{self.regeneration_feedback}"
                )
            files = {
                "requirements-normalised.md": requirements,
                "requirements.md": original_requirements,
                "project-state.md": project_state,
            }
            concept_text = self._text_step(
                recorder, adapter, "concept_write", concept_prompt, files
            )

        def generate_self_review(transcript: str) -> OpenQuestions:
            review_prompt = self._render(
                "concept_self_review",
                {
                    "concept": concept_text,
                    "qa_transcript": transcript or "(none yet — this is the first round)",
                    "project_state": project_state,
                },
            )
            return structured(
                review_prompt,
                {"concept.md": concept_text, "project-state.md": project_state},
                "concept_self_review",
            )

        review = run_bounded_resolution_loop(
            generate_questions=generate_self_review,
            ask_user=ask_user,
            max_rounds=self.max_rounds,
            on_decision=self._record,
            part="self_review",
        )
        if review.resolutions:
            # One extra generate call folds the resolved feedback into a
            # coherent revised concept (T-350), via a dedicated template
            # (T-550) instead of reusing concept_self_review with a manual
            # instruction appended.
            concept_text = self._revise(
                recorder, adapter, concept_text, review.resolutions, draft_text
            )

        concept_text = self._ensure_ready(
            recorder,
            ask_user,
            adapter,
            concept_text,
            draft_text,
            generate_self_review,
            rounds_left=self.max_rounds - review.rounds_asked,
            guard=guard,
            open_questions=brainstorm.questions,
        )

        with _redo_on_failure(recorder):
            phasing_yaml = extract_phasing_yaml(concept_text)
            if self.phasing_policy == "single" and _declares_phases(phasing_yaml):
                # one bounded re-ask folding the phases away (T-620)
                concept_text = self._revise(
                    recorder, adapter, concept_text, [_FOLD_PHASES_INSTRUCTION], None
                )
                phasing_yaml = extract_phasing_yaml(concept_text)
                if _declares_phases(phasing_yaml):
                    raise StageError(
                        "the concept still declares phases although implementation.phasing is "
                        "'single' — everything in the requirements is in scope now (concept §6.3)"
                    )

        guard.write_text(folder.spec_concept_md, concept_text)
        guard.write_text(folder.spec_phasing_yaml, phasing_yaml)
        recorder.close()

        return StageResult(
            outputs_written=[
                folder.spec_open_questions_md,
                folder.spec_concept_md,
                folder.spec_phasing_yaml,
            ]
        )

    def _text_step(
        self,
        recorder: Recorder,
        adapter: TextStageAdapter,
        template: str,
        prompt: str,
        files: dict[str, str],
    ) -> str:
        return recorder.step(
            "model",
            template,
            lambda: (
                adapter.generate(
                    prompt, files, template_name=template, template_version=self.prompt_version
                ).text
            ),
            dump=str,
            load=str,
        )

    def _readiness_check(
        self, recorder: Recorder, adapter: TextStageAdapter, concept_text: str
    ) -> ReadinessSelfCheck:
        prompt = self._render(
            "concept_readiness",
            {"concept": concept_text, "phasing_instruction": self._phasing_instruction()},
        )

        def call(text: str) -> str:
            return adapter.generate(
                text,
                {"concept.md": concept_text},
                template_name="concept_readiness",
                template_version=self.prompt_version,
            ).text

        return recorder.step(
            "model",
            "concept_readiness",
            lambda: parse_structured(call(prompt), ReadinessSelfCheck, re_ask=call, task=prompt),
            dump=ReadinessSelfCheck.model_dump_json,
            load=ReadinessSelfCheck.model_validate_json,
        )

    def _missing_items(
        self, recorder: Recorder, adapter: TextStageAdapter, concept_text: str
    ) -> list[str]:
        check = self._readiness_check(recorder, adapter, concept_text)
        # nothing to decide about phasing in a single-phase project, and a
        # concept that leaves it open is built in one go (PBH-86)
        if self.phasing_policy == "single" or phasing_notice(concept_text):
            check = check.model_copy(update={"phasing_decision": True})
        return check.missing_items()

    def _ensure_ready(
        self,
        recorder: Recorder,
        ask_user: Callable[[InterviewRound], InterviewAnswers],
        adapter: TextStageAdapter,
        concept_text: str,
        draft_text: str | None,
        generate_self_review: Callable[[str], OpenQuestions],
        *,
        rounds_left: int,
        guard: DeclaredIOGuard,
        open_questions: OpenQuestions,
    ) -> str:
        """The model's structured readiness self-assessment (concept §6.4,
        T-720). A missing item becomes a blocking question in the *same*
        bounded interview — the round cap is shared, not reset — followed by
        a revision and one final check; still missing raises. At most two
        readiness calls per run."""
        missing = self._missing_items(recorder, adapter, concept_text)
        if not missing:
            return concept_text
        if rounds_left <= 0:
            recorder.forget_model_calls_since_last_answer()
            raise StageError(
                f"concept is not ready: missing {missing}; the brainstorm round cap "
                f"({self.max_rounds}) is already used up"
            )
        readiness_questions = OpenQuestions(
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
        loop = run_bounded_resolution_loop(
            generate_questions=generate_self_review,
            ask_user=ask_user,
            max_rounds=rounds_left,
            on_decision=self._record,
            first_round=readiness_questions,
            part="readiness",
        )
        guard.write_text(
            self.folder.spec_open_questions_md,
            render_open_questions_md(
                open_questions.model_copy(
                    update={"blocking": [*open_questions.blocking, *readiness_questions.blocking]}
                )
            ),
        )
        concept_text = self._revise(recorder, adapter, concept_text, loop.resolutions, draft_text)
        still_missing = self._missing_items(recorder, adapter, concept_text)
        if still_missing:
            recorder.forget_model_calls_since_last_answer()
            raise StageError(f"concept is not ready: missing {still_missing}")
        return concept_text

    def _revise(
        self,
        recorder: Recorder,
        adapter: TextStageAdapter,
        concept_text: str,
        resolutions: list[str],
        draft_text: str | None,
    ) -> str:
        prompt = self._render(
            "concept_revise",
            {
                "concept": concept_text,
                "resolutions": "\n\n".join(resolutions),
                "draft_note": _DRAFT_NOTE if draft_text is not None else "",
            },
        )
        return self._text_step(
            recorder, adapter, "concept_revise", prompt, {"concept.md": concept_text}
        )
