"""Stage 1b — engineering guidelines (concept §7): generate guidelines from
the concept in a fresh context (no brainstorming history — the stage's only
input is `concept.md`), then consolidate, with the concept winning any
conflict."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml
from pydantic import ValidationError

from harness.adapters.text import TextStageAdapter
from harness.concept_change import (
    ConceptChange,
    change_path,
    concept_hash,
    drop_change,
    read_change,
    write_change,
)
from harness.contracts import CheckCommands, ConsolidationVerdict, parse_structured
from harness.core.clock import Clock
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.journal import DecisionRecord, record_decision
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.stages.base import StageResult, declared_io_for


def parse_consolidation(
    text: str, *, re_ask: Callable[[str], str] | None = None, task: str = ""
) -> ConsolidationVerdict:
    """Parse the consolidation step's structured JSON verdict (T-500):
    `conflict_found` is a first-class boolean the model sets explicitly —
    no more matching the conflict description against a fixed "no
    conflict" phrase list (the historical bug: a model answering "No
    conflicts found." was recorded as a **conflict** because that exact
    phrase wasn't on the list)."""
    return parse_structured(text, ConsolidationVerdict, re_ask=re_ask, task=task)


_YAML_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL)


def extract_check_commands(guidelines_md: str) -> CheckCommands:
    """The `checks:` block of the guidelines as a validated `CheckCommands`
    (T-700). Pure; `StageError` when the block is missing or invalid."""
    for match in _YAML_FENCE_RE.finditer(guidelines_md):
        try:
            loaded: object = yaml.safe_load(match.group(1))
        except yaml.YAMLError as exc:
            raise StageError(f"the guidelines' YAML block is not valid YAML: {exc}") from exc
        if isinstance(loaded, dict) and "checks" in loaded:
            checks: object = cast("dict[str, object]", loaded)["checks"]
            try:
                return CheckCommands.model_validate(checks)
            except ValidationError as exc:
                raise StageError(f"the guidelines' `checks:` block is invalid: {exc}") from exc
    raise StageError("the guidelines contain no fenced YAML block with a `checks:` key")


def render_checks_yaml(checks: CheckCommands) -> str:
    return yaml.safe_dump(checks.model_dump(), sort_keys=False)


def sync_checks_yaml(folder: ProjectFolder) -> CheckCommands | None:
    """Re-derive `spec/checks.yaml` from the current `guidelines.md`, which
    may have been hand-edited at the gate. A guidelines file with no
    `checks:` block (a pre-T-700 project) leaves things alone and returns
    `None`; an invalid block raises."""
    text = folder.read_text(folder.spec_guidelines_md, required=False)
    if text is None:
        return None
    try:
        checks = extract_check_commands(text)
    except StageError as exc:
        if "contain no fenced YAML block" in str(exc):
            return None
        raise
    rendered = render_checks_yaml(checks)
    if folder.read_text(folder.spec_checks_yaml, required=False) != rendered:
        folder.write_text(folder.spec_checks_yaml, rendered)
    return checks


@dataclass
class GuidelinesStage:
    folder: ProjectFolder
    clock: Clock
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    regeneration_feedback: str | None = None

    @property
    def inputs(self) -> list[Path]:
        return [self.folder.spec_concept_md, self.folder.spec_project_state_md]

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.spec_guidelines_md,
            self.folder.spec_checks_yaml,
            change_path(self.folder),
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
        ]

    def _render(self, name: str, variables: dict[str, str]) -> str:
        return render_prompt(name, self.prompt_version, variables, template_dir=self.template_dir)

    def _with_checks(
        self,
        adapter: TextStageAdapter,
        prompt: str,
        files: dict[str, str],
        guidelines_text: str,
    ) -> tuple[str, CheckCommands]:
        """The guidelines with a valid `checks:` block: one bounded re-ask
        when it is missing or invalid, then `StageError` (T-700)."""
        try:
            return guidelines_text, extract_check_commands(guidelines_text)
        except StageError as exc:
            problem = str(exc)
        retry = adapter.generate(
            f"{prompt}\n\nYour previous guidelines were rejected: {problem}. Respond with the "
            "complete guidelines again, ending with the fenced YAML `checks:` block "
            "(`test` is required and non-empty; every value is a list of arguments).",
            files,
            template_name="guidelines",
            template_version=self.prompt_version,
        ).text
        return retry, extract_check_commands(retry)

    def run(
        self, folder: ProjectFolder, adapter: TextStageAdapter, rendered_prompt: str
    ) -> StageResult:
        guard = declared_io_for(self, folder)
        concept_text = guard.read_text(folder.spec_concept_md) or ""
        project_state = guard.read_text(folder.spec_project_state_md) or ""

        guidelines_prompt = self._render(
            "guidelines", {"concept": concept_text, "project_state": project_state}
        )
        if self.regeneration_feedback is not None:
            guidelines_prompt += (
                "\n\n## Human feedback from a rejected prior attempt — address it:\n"
                f"{self.regeneration_feedback}"
            )
        change = read_change(folder)
        kept = (
            change
            if change is not None and change.rejected and change.base == concept_hash(concept_text)
            else None
        )
        if kept is not None:
            # the user rejected changing the concept: every rewrite is told so
            guidelines_prompt += f"\n\n## The concept is fixed\n{kept.instruction}"
        guidelines_files = {"concept.md": concept_text, "project-state.md": project_state}
        guidelines_text = adapter.generate(
            guidelines_prompt,
            guidelines_files,
            template_name="guidelines",
            template_version=self.prompt_version,
        ).text
        guidelines_text, checks = self._with_checks(
            adapter, guidelines_prompt, guidelines_files, guidelines_text
        )
        guard.write_text(folder.spec_guidelines_md, guidelines_text)
        guard.write_text(folder.spec_checks_yaml, render_checks_yaml(checks))
        outputs_written = [folder.spec_guidelines_md, folder.spec_checks_yaml]

        if kept is None:
            drop_change(folder)

        consolidation_prompt = self._render(
            "guidelines_consolidation", {"concept": concept_text, "guidelines": guidelines_text}
        )
        consolidation_files = {"concept.md": concept_text, "guidelines.md": guidelines_text}
        consolidation_text = adapter.generate(
            consolidation_prompt,
            consolidation_files,
            template_name="guidelines_consolidation",
            template_version=self.prompt_version,
        ).text

        def _re_ask(followup: str) -> str:
            return adapter.generate(
                followup,
                consolidation_files,
                template_name="guidelines_consolidation",
                template_version=self.prompt_version,
            ).text

        outcome = parse_consolidation(consolidation_text, re_ask=_re_ask, task=consolidation_prompt)

        if outcome.conflict_found:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict=outcome.conflict or "",
                    resolution=outcome.resolution or "",
                    reasoning="concept outranks guidelines (concept §7)",
                ),
            )
            outputs_written += [folder.journal_decisions_md, folder.journal_decisions_json]

            revised = outcome.revised_concept
            if kept is None and revised is not None and revised != concept_text:
                write_change(
                    folder,
                    ConceptChange(
                        conflict=outcome.conflict or "",
                        resolution=outcome.resolution or "",
                        revised_concept=revised,
                        base=concept_hash(concept_text),
                    ),
                )
                outputs_written.append(change_path(folder))

        if kept is not None:
            write_change(folder, kept.model_copy(update={"adapted": True}))

        return StageResult(outputs_written=outputs_written)
