"""Stage 0a — requirements normalisation (T-680, concept v1.1 section 6.0.1).

Turns the user's `requirements.md` into a structured, traceable form with
stable ids (`spec/requirements-normalised.md` + `.json`). The binding rule:
the step may *restructure* the requirements, never *reinterpret* them. The
original is never modified and stays the authority; every normalised item
quotes its source, nothing may be added, and anything unclassifiable is shown
to the user instead of being dropped. The coverage check that enforces this is
pure code (`split_atoms`, `check_coverage`), not model judgement.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from harness.adapters.text import TextStageAdapter
from harness.contracts import NormalisedRequirements, RequirementItem, parse_structured
from harness.core.clock import Clock
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.journal import DecisionRecord, record_decision
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.stages.base import StageResult, declared_io_for

_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(\[])")
_RULE_RE = re.compile(r"^[\s\-=_*]+$")
_WORD_RE = re.compile(r"\w+")
_DRAFT_PREFIX = "draft:"
_OVERLAP_THRESHOLD = 0.6
_MIN_SHARED_TOKENS = 2

_REQUIREMENT_LINE_RE = re.compile(
    r"^- \*\*(R-\d{3})\*\* \((must|should|could), (\w+)\): (.+)$", re.MULTILINE
)


def split_atoms(text: str) -> list[str]:
    """The sentences and bullets of the original text — the units the
    coverage check compares against. Headings and rules carry no requirement
    and are skipped."""
    atoms: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or _RULE_RE.match(line):
            continue
        line = _BULLET_RE.sub("", line).strip()
        for sentence in _SENTENCE_SPLIT_RE.split(line):
            candidate = sentence.strip()
            if _WORD_RE.search(candidate):
                atoms.append(candidate)
    return atoms


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _matches(left: str, right: str) -> bool:
    """Normalised substring in either direction, or at least 60% token
    overlap relative to the shorter side (and at least two shared tokens)."""
    left_tokens, right_tokens = _tokens(left), _tokens(right)
    if not left_tokens or not right_tokens:
        return False
    left_norm, right_norm = " ".join(left_tokens), " ".join(right_tokens)
    if left_norm in right_norm or right_norm in left_norm:
        return True
    shared = len(set(left_tokens) & set(right_tokens))
    smaller = min(len(set(left_tokens)), len(set(right_tokens)))
    return shared >= _MIN_SHARED_TOKENS and shared / smaller >= _OVERLAP_THRESHOLD


def _strip_draft_prefix(source: str) -> str:
    stripped = source.strip()
    if stripped.lower().startswith(_DRAFT_PREFIX):
        return stripped[len(_DRAFT_PREFIX) :].strip()
    return stripped


@dataclass(frozen=True)
class CoverageReport:
    """What the coverage check found: original atoms no item quotes, and
    items whose `source` is not in the original (or the draft)."""

    uncovered_atoms: list[str] = field(default_factory=list[str])
    ungrounded_ids: list[str] = field(default_factory=list[str])

    @property
    def clean(self) -> bool:
        return not self.uncovered_atoms and not self.ungrounded_ids


def check_coverage(
    original_atoms: list[str],
    items: list[RequirementItem],
    *,
    draft_atoms: list[str] | None = None,
    unclassified: list[str] | None = None,
) -> CoverageReport:
    """An atom is *covered* when some item's source matches it (or the model
    listed it as unclassified — shown to the user, so not dropped); an item is
    *grounded* when its source matches an atom of the original (or, for a
    `draft:` source, of the draft)."""
    sources = [_strip_draft_prefix(item.source) for item in items]
    flagged = unclassified or []
    uncovered = [
        atom
        for atom in original_atoms
        if not any(_matches(atom, source) for source in sources)
        and not any(_matches(atom, entry) for entry in flagged)
    ]
    known = [*original_atoms, *(draft_atoms or [])]
    ungrounded = [
        item.id
        for item, source in zip(items, sources, strict=True)
        if not any(_matches(atom, source) for atom in known)
    ]
    return CoverageReport(uncovered_atoms=uncovered, ungrounded_ids=ungrounded)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def render_normalised_md(model: NormalisedRequirements, report: CoverageReport) -> str:
    """The human-readable `requirements-normalised.md`: sections in a fixed
    order, ids first, with the coverage findings visible at the end."""
    lines = [f"# {model.title or 'Requirements'}", ""]
    if model.summary:
        lines += ["## Summary", "", model.summary, ""]
    if model.goals:
        lines += ["## Goals", ""] + [f"- {goal}" for goal in model.goals] + [""]
    lines += ["## Requirements", ""]
    for item in model.requirements:
        lines.append(f"- **{item.id}** ({item.priority}, {item.kind}): {_one_line(item.text)}")
        lines.append(f'  - Source: "{_one_line(item.source)}"')
        if item.acceptance_hint:
            lines.append(f"  - Acceptance: {_one_line(item.acceptance_hint)}")
    lines.append("")
    if model.out_of_scope:
        lines += ["## Out of scope", ""] + [f"- {entry}" for entry in model.out_of_scope] + [""]
    if model.glossary:
        lines += ["## Glossary", ""]
        lines += [f"- **{term}**: {meaning}" for term, meaning in model.glossary.items()]
        lines.append("")
    if model.ambiguities:
        lines += ["## Flagged ambiguities", ""]
        for ambiguity in model.ambiguities:
            related = (
                f" ({', '.join(ambiguity.requirement_ids)})" if ambiguity.requirement_ids else ""
            )
            lines.append(f"- [{ambiguity.id}]{related} {_one_line(ambiguity.question)}")
        lines.append("")
    not_classified = [*model.unclassified, *report.uncovered_atoms]
    if not_classified:
        lines += ["## Not classified — please check", ""]
        lines += [f"- {_one_line(entry)}" for entry in not_classified] + [""]
    if report.ungrounded_ids:
        by_id = {item.id: item for item in model.requirements}
        lines += ["## Unsourced — possible invention", ""]
        for item_id in report.ungrounded_ids:
            item = by_id[item_id]
            lines.append(f'- {item_id}: {_one_line(item.text)} (claimed source: "{item.source}")')
        lines.append("")
    return "\n".join(lines)


@dataclass(frozen=True)
class RequirementLine:
    """One requirement as read back from the (possibly hand-edited) markdown."""

    id: str
    priority: str
    kind: str
    text: str


def parse_requirement_lines(markdown: str) -> list[RequirementLine]:
    """The requirement ids, priorities and texts of a rendered normalised
    file. The markdown — not the JSON — is the authority downstream, so a
    hand-edit at the gate is honoured (T-680)."""
    return [
        RequirementLine(id=m.group(1), priority=m.group(2), kind=m.group(3), text=m.group(4))
        for m in _REQUIREMENT_LINE_RE.finditer(markdown)
    ]


_AMBIGUITY_LINE_RE = re.compile(r"^- \[(AMB-\d+)\](?: \(([^)]*)\))? (.+)$", re.MULTILINE)


def parse_ambiguity_lines(markdown: str) -> list[str]:
    """The flagged ambiguities of a normalised file as `AMB-1: question`
    lines, for the brainstorm prompt (T-680)."""
    return [f"{m.group(1)}: {m.group(3)}" for m in _AMBIGUITY_LINE_RE.finditer(markdown)]


def render_coverage_feedback(report: CoverageReport) -> str:
    """The text that makes the one bounded re-ask repair coverage gaps."""
    parts = [
        "Your normalisation does not match the original requirements. Respond again with the "
        "complete corrected JSON object."
    ]
    if report.uncovered_atoms:
        parts.append(
            "These sentences/bullets of the original are quoted by no requirement — cover each "
            "with a requirement whose `source` quotes it verbatim, or list it under "
            "`unclassified`:\n" + "\n".join(f"- {atom}" for atom in report.uncovered_atoms)
        )
    if report.ungrounded_ids:
        parts.append(
            "These requirements have a `source` that is not in the original — quote the original "
            "verbatim, or remove the requirement (an inferred need is an ambiguity, never a "
            "requirement):\n" + "\n".join(f"- {item_id}" for item_id in report.ungrounded_ids)
        )
    return "\n\n".join(parts)


def passthrough_requirements(atoms: list[str]) -> NormalisedRequirements:
    """`requirements.mode: passthrough`: one functional requirement per atom,
    `source == text`, no ambiguities, no model call."""
    if not atoms:
        raise StageError("requirements.md contains no requirement statements to normalise")
    return NormalisedRequirements(
        title="Requirements",
        requirements=[
            RequirementItem(id=f"R-{index:03d}", kind="functional", text=atom, source=atom)
            for index, atom in enumerate(atoms, start=1)
        ],
    )


@dataclass
class RequirementsStage:
    folder: ProjectFolder
    clock: Clock
    mode: str = "model"
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    regeneration_feedback: str | None = None
    # a second source (T-630): its items carry `draft: ...` quotes
    concept_draft: Path | None = None

    @property
    def inputs(self) -> list[Path]:
        declared = [self.folder.requirements_md, self.folder.instructions_md]
        return [*declared, self.concept_draft] if self.concept_draft is not None else declared

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.spec_requirements_normalised_md,
            self.folder.spec_requirements_normalised_json,
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
        ]

    def run(
        self, folder: ProjectFolder, adapter: TextStageAdapter, rendered_prompt: str
    ) -> StageResult:
        guard = declared_io_for(self, folder)
        original = guard.read_text(folder.requirements_md) or ""
        instructions = guard.read_text(folder.instructions_md, required=False) or ""
        draft = guard.read_text(self.concept_draft) if self.concept_draft is not None else None
        atoms = split_atoms(original)
        draft_atoms = split_atoms(draft) if draft is not None else []

        if self.mode == "passthrough":
            model = passthrough_requirements(atoms)
        else:
            model = self._normalise_with_model(adapter, original, instructions, draft)
        report = check_coverage(
            atoms, model.requirements, draft_atoms=draft_atoms, unclassified=model.unclassified
        )
        if self.mode != "passthrough":
            model, report = self._repair_once(
                adapter, original, instructions, draft, atoms, draft_atoms, model, report
            )
            if not report.clean:
                self._record_gap(report)

        guard.write_text(
            folder.spec_requirements_normalised_md, render_normalised_md(model, report)
        )
        payload = model.model_dump(mode="json")
        payload["coverage"] = {
            "uncovered_atoms": report.uncovered_atoms,
            "ungrounded_ids": report.ungrounded_ids,
        }
        guard.write_text(
            folder.spec_requirements_normalised_json,
            json.dumps(payload, indent=2, sort_keys=True),
        )
        return StageResult(
            outputs_written=[
                folder.spec_requirements_normalised_md,
                folder.spec_requirements_normalised_json,
            ]
        )

    # -- model path ---------------------------------------------------------

    def _prompt(self, original: str, instructions: str, draft: str | None) -> str:
        prompt = render_prompt(
            "requirements_normalise",
            self.prompt_version,
            {
                "requirements": original,
                "instructions": instructions or "(none)",
                "draft_concept": draft or "(none)",
            },
            template_dir=self.template_dir,
        )
        if self.regeneration_feedback is not None:
            prompt += (
                "\n\n## Human feedback from a rejected prior attempt — address it:\n"
                f"{self.regeneration_feedback}"
            )
        return prompt

    def _call(
        self, adapter: TextStageAdapter, original: str, instructions: str, draft: str | None
    ) -> Callable[[str], str]:
        files = {"requirements.md": original}
        if instructions:
            files["instructions.md"] = instructions
        if draft is not None:
            files["draft-concept.md"] = draft

        def call(text: str) -> str:
            return adapter.generate(
                text,
                files,
                template_name="requirements_normalise",
                template_version=self.prompt_version,
            ).text

        return call

    def _normalise_with_model(
        self, adapter: TextStageAdapter, original: str, instructions: str, draft: str | None
    ) -> NormalisedRequirements:
        call = self._call(adapter, original, instructions, draft)
        prompt = self._prompt(original, instructions, draft)
        return parse_structured(call(prompt), NormalisedRequirements, re_ask=call, task=prompt)

    def _repair_once(
        self,
        adapter: TextStageAdapter,
        original: str,
        instructions: str,
        draft: str | None,
        atoms: list[str],
        draft_atoms: list[str],
        model: NormalisedRequirements,
        report: CoverageReport,
    ) -> tuple[NormalisedRequirements, CoverageReport]:
        """Exactly one coverage re-ask. A re-ask that cannot be parsed keeps
        the first result — never a crash, never a silent drop."""
        if report.clean:
            return model, report
        call = self._call(adapter, original, instructions, draft)
        prompt = (
            f"{self._prompt(original, instructions, draft)}\n\n{render_coverage_feedback(report)}"
        )
        try:
            repaired = parse_structured(
                call(prompt), NormalisedRequirements, re_ask=call, task=prompt
            )
        except StageError:
            return model, report
        return repaired, check_coverage(
            atoms,
            repaired.requirements,
            draft_atoms=draft_atoms,
            unclassified=repaired.unclassified,
        )

    def _record_gap(self, report: CoverageReport) -> None:
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict=(
                    f"requirements normalisation left {len(report.uncovered_atoms)} original "
                    f"statement(s) unclassified and {len(report.ungrounded_ids)} requirement(s) "
                    "unsourced after one re-ask"
                ),
                resolution=(
                    "kept them visible in requirements-normalised.md under 'Not classified' and "
                    "'Unsourced' for the user to check at the gate"
                ),
                reasoning=(
                    "the normalised form may restructure but never silently drop or invent "
                    "requirements (T-680, concept v1.1 section 6.0.1)"
                ),
            ),
        )
