"""Structured, pydantic-validated model-output contracts (T-500).

Several stages used to scrape free-form prose with regexes/keyword
matching — brittle by construction: a model answering "No conflicts
found." (not the exact phrase `"no conflict"`) was recorded as a
**conflict** by `guidelines.py`'s old `_NO_CONFLICT_PHRASES` check, and a
concept mentioning the word "phase" anywhere passed `concept.py`'s old
keyword-sniffed readiness check. This module replaces that pattern: every
prompt that feeds a *parser* demands a machine-validatable JSON object,
validated here against a pydantic model, with exactly one bounded re-ask
on failure before giving up loudly.
"""

import json
import re
from collections.abc import Callable, Collection
from typing import Literal, Protocol, Self, cast

from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from harness.core.errors import DagReferenceError, UnusableAnswer
from harness.dag import normalise_ticket_id

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


class ProposedAnswer(BaseModel):
    """One answer the model proposes for a blocking question (PBH-87)."""

    text: str
    consequence: str = ""
    recommended: bool = False

    @field_validator("consequence", "recommended", mode="before")
    @classmethod
    def _null_is_unset(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            return False if info.field_name == "recommended" else ""
        return value

    @field_validator("text")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a proposed answer needs a text")
        return value.strip()


def _usable_proposals(value: object) -> list[ProposedAnswer]:
    """2 to 4 different answers, at most one recommended. Anything else gives
    none: the question is then asked as free text, the run goes on."""
    if not isinstance(value, list):
        return []
    proposals: list[ProposedAnswer] = []
    for entry in cast("list[object]", value):
        try:
            proposals.append(
                ProposedAnswer.model_validate({"text": entry} if isinstance(entry, str) else entry)
            )
        except ValidationError:
            return []
    usable = (
        2 <= len(proposals) <= 4
        and sum(p.recommended for p in proposals) <= 1
        and len({p.text for p in proposals}) == len(proposals)
    )
    return proposals if usable else []


class QuestionItem(BaseModel):
    """One interview item: an assumption (`A-1`), a blocking question
    (`Q-1`) or a suggested improvement (`S-1`); the id is assigned by the
    model per the template and addresses the item in the user's answers."""

    id: str
    text: str
    severity: str = "med"
    # proposed answers, only for blocking questions
    options: list[ProposedAnswer] = []

    @field_validator("options", mode="before")
    @classmethod
    def _only_usable_options(cls, value: object) -> list[ProposedAnswer]:
        return _usable_proposals(value)

    def ordered_options(self) -> list[ProposedAnswer]:
        """The proposals as they are shown: the recommended one first."""
        return sorted(self.options, key=lambda option: not option.recommended)

    @field_validator("id")
    @classmethod
    def _non_empty_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("an interview item needs a non-empty id")
        return value.strip()


_ITEM_PREFIXES = {"assumptions": "A", "blocking": "Q", "suggestions": "S"}


def _given_id(entry: object) -> str:
    if isinstance(entry, QuestionItem):
        return entry.id
    if isinstance(entry, dict):
        return str(cast("dict[str, object]", entry).get("id", "")).strip()
    return ""


class OpenQuestions(BaseModel):
    """Structured form of Stage 1a's brainstorm output (concept §6.1)."""

    assumptions: list[QuestionItem] = []
    blocking: list[QuestionItem] = []
    suggestions: list[QuestionItem] = []

    @model_validator(mode="before")
    @classmethod
    def _sentences_become_items(cls, data: object) -> object:
        """A model may send an entry as a plain sentence instead of an
        object; it becomes an item with a free id (PBH-85)."""
        if not isinstance(data, dict):
            return data
        lists = dict(cast("dict[str, object]", data))
        entries = {
            name: cast("list[object]", lists[name])
            for name in _ITEM_PREFIXES
            if isinstance(lists.get(name), list)
        }
        taken = {
            _given_id(entry) for group in entries.values() for entry in group if entry is not None
        }
        for name, group in entries.items():
            items: list[object] = []
            number = 0
            for entry in group:
                if not isinstance(entry, str):
                    items.append(entry)
                elif entry.strip():
                    number += 1
                    while f"{_ITEM_PREFIXES[name]}-{number}" in taken:
                        number += 1
                    items.append({"id": f"{_ITEM_PREFIXES[name]}-{number}", "text": entry.strip()})
            lists[name] = items
        return lists

    @model_validator(mode="after")
    def _options_only_for_blocking(self) -> Self:
        for item in (*self.assumptions, *self.suggestions):
            item.options = []
        return self

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [i.id for i in (*self.assumptions, *self.blocking, *self.suggestions)]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"interview item ids must be unique, repeated: {duplicates}")
        return self


class InterviewRound(OpenQuestions):
    """The items put to the user in one round (T-630)."""

    round: int = 1
    # which part of the interview asks: "first", "self_review" or "readiness"
    part: str = "first"


class ItemDecision(BaseModel):
    """The user's decision on one interview item, addressed by id."""

    id: str
    decision: Literal["answer", "accept", "reject", "defer"]
    text: str = ""


class InterviewAnswers(BaseModel):
    """The user's reply to one `InterviewRound`."""

    items: list[ItemDecision] = []


def render_open_questions_md(questions: OpenQuestions) -> str:
    """The human-readable `spec/open-questions.md`, rendered from the
    validated structure: three sections, ids and severities (T-630)."""

    def section(title: str, items: list[QuestionItem]) -> list[str]:
        lines = [f"## {title}", ""]
        for i in items:
            lines.append(f"- [{i.id}] [{i.severity}] {i.text}")
            for option in i.ordered_options():
                mark = " (recommended)" if option.recommended else ""
                about = f": {option.consequence}" if option.consequence else ""
                lines.append(f"  - Proposed answer{mark}: {option.text}{about}")
        return [*lines, ""]

    lines = ["# Open questions", ""]
    lines += section("Assumptions (proceeding unless corrected)", questions.assumptions)
    lines += section("Decisions needed (blocking)", questions.blocking)
    lines += section("Suggested improvements (optional)", questions.suggestions)
    return "\n".join(lines)


_REQUIREMENT_ID_RE = re.compile(r"^R-\d{3}$")
_AMBIGUITY_ID_RE = re.compile(r"^AMB-\d+$")


class RequirementItem(BaseModel):
    """One verifiable statement derived from the user's requirements, with
    the verbatim source it was derived from (T-680)."""

    id: str
    kind: Literal["functional", "non_functional", "constraint", "interface", "data", "quality"]
    text: str = Field(min_length=1)
    source: str = Field(min_length=1)
    priority: Literal["must", "should", "could"] = "must"
    acceptance_hint: str = ""

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if _REQUIREMENT_ID_RE.match(value) is None:
            raise ValueError(f"requirement id must look like R-001, got {value!r}")
        return value


class FlaggedAmbiguity(BaseModel):
    """Something the input itself left open — flagged, never resolved here."""

    id: str
    requirement_ids: list[str] = []
    question: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if _AMBIGUITY_ID_RE.match(value) is None:
            raise ValueError(f"ambiguity id must look like AMB-1, got {value!r}")
        return value


class NormalisedRequirements(BaseModel):
    """Stage 0a's artifact: the user's requirements restructured, never
    reinterpreted (T-680, concept v1.1 section 6.0.1)."""

    language: str = "en"
    title: str = ""
    summary: str = ""
    goals: list[str] = []
    requirements: list[RequirementItem] = Field(min_length=1)
    out_of_scope: list[str] = []
    glossary: dict[str, str] = {}
    ambiguities: list[FlaggedAmbiguity] = []
    unclassified: list[str] = []

    @model_validator(mode="after")
    def _unique_requirement_ids(self) -> Self:
        ids = [item.id for item in self.requirements]
        if len(set(ids)) != len(ids):
            raise ValueError("requirement ids must be unique")
        return self


class Inventory(BaseModel):
    """Deterministic inventory of the project tree (T-610)."""

    directories: dict[str, int] = {}  # top-level directory -> file count (recursive)
    root_files: list[str] = []
    languages: dict[str, float] = {}  # language -> share of source files (0..1)
    manifests: list[str] = []
    test_dirs: list[str] = []
    total_files: int = 0
    total_lines: int = 0
    prior_increments: list[str] = []


class SurveySummary(BaseModel):
    """The model-written part of the project survey (empty for greenfield)."""

    architecture: str = ""
    main_components: str = ""
    conventions: str = ""
    entry_points: str = ""
    test_build_commands: str = ""
    risks: str = ""


class ProjectSurvey(BaseModel):
    """Stage 0's artifact: `spec/project-state.md` + `.json` (T-610)."""

    mode: Literal["greenfield", "existing"]
    inventory: Inventory = Inventory()
    summary: SurveySummary = SurveySummary()
    suggested_checks: list[str] = []


class ReadinessSelfCheck(BaseModel):
    """The model's own structured assessment against the concept §6.4
    readiness checklist — replaces keyword-sniffing the rendered concept
    text for phrases like "tech stack"."""

    component_breakdown: bool
    data_model: bool
    external_interfaces: bool
    technology_stack: bool
    data_control_flows: bool
    phasing_decision: bool
    # item -> the concept excerpt or heading that satisfies it (T-720)
    evidence: dict[str, str] = {}

    def missing_items(self) -> list[str]:
        labels = {
            "component_breakdown": "component breakdown and responsibilities",
            "data_model": "data model / key entities",
            "external_interfaces": "external interfaces and integrations",
            "technology_stack": "technology stack",
            "data_control_flows": "major data and control flows",
            "phasing_decision": "phasing decision",
        }
        return [label for field, label in labels.items() if not getattr(self, field)]


class CheckCommands(BaseModel):
    """The project's automated check commands, declared by the guidelines
    and frozen with the spec (T-700). Each field is one command argv; an
    empty list means "not declared"."""

    test: list[str] = Field(min_length=1)
    lint: list[str] = []
    format: list[str] = []
    types: list[str] = []
    # `append_paths`: the gate appends the ticket's declared test paths (or
    # the epic e2e directory) to `test`; `none`: `test` is run as written.
    test_scope_style: Literal["append_paths", "none"] = "append_paths"
    e2e_test: list[str] | None = None

    def summary(self) -> str:
        """One line for `harness status`."""
        parts = [
            f"{name}={' '.join(argv)}"
            for name, argv in (
                ("test", self.test),
                ("lint", self.lint),
                ("format", self.format),
                ("types", self.types),
                ("e2e", self.e2e_test or []),
            )
            if argv
        ]
        return "; ".join(parts)


class ConsolidationVerdict(BaseModel):
    """Stage 1b's concept/guidelines consolidation check (concept §7).
    `conflict_found` is a first-class boolean — no more matching the
    conflict-description text against a fixed phrase list."""

    conflict_found: bool
    conflict: str | None = None
    resolution: str | None = None
    revised_concept: str | None = None


class TicketConnections(BaseModel):
    depends_on: list[str] = []
    blocks: list[str] = []
    relates_to: list[str] = []

    @field_validator("depends_on", "blocks", "relates_to")
    @classmethod
    def _normalise_ids(cls, value: list[str]) -> list[str]:
        """Bare 3-digit ids however the model spelled them (`T-010`, `010-x`);
        a reference to the overview (`000`) is dropped — never a node."""
        ids: list[str] = []
        for item in value:
            if not item.strip():
                continue
            try:
                ids.append(normalise_ticket_id(item))
            except DagReferenceError as exc:
                raise ValueError(str(exc)) from exc
        return [i for i in ids if i != "000"]


_TICKET_ID_RE = re.compile(r"^\d{3}$")
_EPIC_ID_RE = re.compile(r"^E\d{2}$")


class Epic(BaseModel):
    """A vertically cohesive slice of the concept delivering one externally
    observable capability, verifiable by an end-to-end acceptance test
    (T-640, concept v1.1 section 9)."""

    id: str
    slug: str
    goal: str
    capability: str
    acceptance_scenarios: list[str] = Field(min_length=1)
    depends_on_epics: list[str] = []
    definition_of_done: str
    # the normalised requirements (T-680) this epic delivers
    requirement_ids: list[str] = []

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if _EPIC_ID_RE.fullmatch(value) is None:
            raise ValueError(f"epic id must look like E01, got {value!r}")
        return value


_SLUG_RE = re.compile(r"[a-z0-9-]{1,80}")


def _check_slugs(slugs: list[str]) -> None:
    """A slug from the model becomes part of a file name (PBH-65). Checked on
    the model's answer only: existing files keep the names they have."""
    bad = [slug for slug in slugs if not _SLUG_RE.fullmatch(slug)]
    if bad:
        raise ValueError(
            f"invalid slug(s) {bad}: use 1 to 80 lowercase letters, digits and hyphens"
        )


def is_folder_name(name: str) -> bool:
    """Whether a phase id can safely name a directory (PBH-65)."""
    return (
        0 < len(name) <= 80
        and name not in (".", "..")
        and name.isprintable()
        and not {"/", "\\"} & set(name)
    )


class EpicPlan(BaseModel):
    """Stage 2's first output: the overview prose plus at least one epic."""

    overview_md: str
    epics: list[Epic] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_epic_ids(self) -> Self:
        _check_slugs([epic.slug for epic in self.epics])
        ids = [epic.id for epic in self.epics]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate epic ids in the epic plan: {ids}")
        return self


class TicketItem(BaseModel):
    id: str
    slug: str
    body: str
    epic: str
    tests: list[str] = Field(min_length=1)
    phase: str | None = None
    connections: TicketConnections = TicketConnections()

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if _TICKET_ID_RE.fullmatch(value) is None:
            raise ValueError(f"ticket id must be 3 digits, got {value!r}")
        return value


class TicketSet(BaseModel):
    """One epic's ticket batch (concept section 9); the overview is not a
    ticket here — it comes from the `EpicPlan`."""

    tickets: list[TicketItem]

    @model_validator(mode="after")
    def _safe_slugs(self) -> Self:
        _check_slugs([ticket.slug for ticket in self.tickets])
        phases = [t.phase for t in self.tickets if t.phase and not is_folder_name(t.phase)]
        if phases:
            raise ValueError(f"invalid phase name(s) {phases}: use the id of a declared phase")
        return self


Severity = Literal["blocker", "major", "minor", "nit"]
FindingStatus = Literal["open", "resolved", "declined_accepted", "declined_rejected"]
Verdict = Literal["pass", "changes_requested"]
DEFAULT_BLOCKING_SEVERITIES: tuple[Severity, ...] = ("blocker", "major")
_UNRESOLVED: tuple[FindingStatus, ...] = ("open", "declined_rejected")


class Finding(BaseModel):
    """One reviewer observation with a stable id (T-650). Ids are `F-NNN`;
    `F-OBJ-N` is synthetic (a failed objective check), `F-RPT-N` marks a
    missing or invalid report."""

    id: str
    severity: Severity
    category: str = "other"
    location: str = ""
    description: str
    required_action: str = ""
    status: FindingStatus = "open"
    note: str = ""

    @property
    def from_harness(self) -> bool:
        """Created by the harness from what it checks itself, anew each round:
        a failed check (`F-OBJ-`) or a missing report (`F-RPT-`)."""
        return self.id.startswith(("F-OBJ-", "F-RPT-"))

    @property
    def is_unresolved(self) -> bool:
        return self.status in _UNRESOLVED

    def render(self) -> str:
        where = f" {self.location}" if self.location else ""
        return f"{self.id} [{self.severity}]{where} — {self.description}"


class ReviewFindings(BaseModel):
    """The full findings ledger of one review round: prior findings with
    updated status plus new ones (T-650)."""

    round: int = 1
    verdict: Verdict
    findings: list[Finding] = []
    summary: str = ""

    def validate_verdict(self, blocking: Collection[str]) -> "ReviewFindings":
        """A `pass` that still carries an unresolved finding of a blocking
        severity is downgraded to `changes_requested`, never silently
        accepted."""
        if self.verdict != "pass":
            return self
        offenders = [f for f in self.findings if f.is_unresolved and f.severity in blocking]
        if not offenders:
            return self
        note = (
            "verdict downgraded to changes_requested: unresolved blocking finding(s) "
            + ", ".join(f.id for f in offenders)
        )
        return self.model_copy(
            update={
                "verdict": "changes_requested",
                "summary": f"{self.summary}\n[{note}]".strip(),
            }
        )

    def unresolved(self) -> list[Finding]:
        return [f for f in self.findings if f.is_unresolved]


class Proposal(BaseModel):
    """One concrete way out of an escalation (T-650)."""

    id: int
    title: str
    description: str
    action: Literal[
        "accept_argument",
        "waive",
        "split_ticket",
        "change_approach",
        "amend_criteria",
        "add_tickets",
        "other",
    ] = "other"
    finding_ids: list[str] = []
    recommended: bool = False

    @field_validator("recommended", mode="before")
    @classmethod
    def _only_a_clear_yes(cls, value: object) -> bool:
        # anything else must not discard the model's proposals
        return value is True or (isinstance(value, str) and value.strip().lower() == "true")


class EscalationProposals(BaseModel):
    proposals: list[Proposal]

    @field_validator("proposals")
    @classmethod
    def _at_least_two(cls, value: list[Proposal]) -> list[Proposal]:
        if len(value) < 2:
            raise ValueError("an escalation needs at least 2 proposals")
        # of several recommendations the first one counts
        first = next((i for i, p in enumerate(value) if p.recommended), None)
        return [p.model_copy(update={"recommended": i == first}) for i, p in enumerate(value)]


class DecisionItem(BaseModel):
    conflict: str
    resolution: str
    reasoning: str = ""


class FindingResponse(BaseModel):
    finding_id: str
    action: Literal["fixed", "partially_fixed", "declined"]
    explanation: str = ""


def _is_blank_question(value: object) -> bool:
    if isinstance(value, dict):
        data = cast("dict[str, object]", value)
        value = data.get("question", data.get("text"))
    return isinstance(value, str) and not value.strip()


class OpenQuestion(BaseModel):
    """A question of the implementer to the user, with proposed answers
    (PBH-94). A plain text is a question without any."""

    question: str
    options: list[ProposedAnswer] = []

    @model_validator(mode="before")
    @classmethod
    def _from_text(cls, value: object) -> object:
        if isinstance(value, str):
            return {"question": value}
        if isinstance(value, dict):
            data = dict(cast("dict[str, object]", value))
            if "question" not in data:
                # never lose a question over the name of its key
                data["question"] = data.pop("text", None) or json.dumps(value, ensure_ascii=False)
            return data
        return value

    @field_validator("options", mode="before")
    @classmethod
    def _only_usable_options(cls, value: object) -> list[ProposedAnswer]:
        return _usable_proposals(value)

    def ordered_options(self) -> list[ProposedAnswer]:
        """The proposals as they are shown: the recommended one first."""
        return sorted(self.options, key=lambda option: not option.recommended)


class ResolutionReport(BaseModel):
    """The implementer's structured report for one round (T-660): what it
    did, what it decided, and — per prior finding — whether it fixed or
    declined it. The orchestrator is the single `DECISIONS.md` writer."""

    round: int = 1
    summary: str = ""
    changed_files: list[str] = []
    deviations: list[str] = []
    decisions: list[DecisionItem] = []
    finding_responses: list[FindingResponse] = []
    open_questions: list[OpenQuestion] = []

    @field_validator("open_questions", mode="before")
    @classmethod
    def _without_blank_ones(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        return [q for q in cast("list[object]", value) if not _is_blank_question(q)]

    def validate_against(self, prior: "ReviewFindings | None") -> "ResolutionReport":
        """Every prior finding that is still `open` or `declined_rejected`
        needs a response; a missing one is added as `declined` with
        "(no response given)" so the reviewer sees the gap."""
        if prior is None:
            return self
        answered = {r.finding_id for r in self.finding_responses}
        added = [
            FindingResponse(finding_id=f.id, action="declined", explanation="(no response given)")
            for f in prior.findings
            if f.is_unresolved and f.id not in answered
        ]
        if not added:
            return self
        return self.model_copy(update={"finding_responses": [*self.finding_responses, *added]})

    def render(self) -> str:
        lines = [f"Round {self.round} resolution report", "", self.summary or "(no summary)"]
        if self.changed_files:
            lines += ["", "Changed files: " + ", ".join(self.changed_files)]
        if self.deviations:
            lines += ["", "Deviations:"] + [f"- {d}" for d in self.deviations]
        if self.decisions:
            lines += ["", "Decisions:"] + [
                f"- {d.conflict} -> {d.resolution} ({d.reasoning})" for d in self.decisions
            ]
        if self.finding_responses:
            lines += ["", "Responses to findings:"] + [
                f"- {r.finding_id}: {r.action} — {r.explanation}" for r in self.finding_responses
            ]
        if self.open_questions:
            lines += ["", "Open questions:"] + [f"- {q.question}" for q in self.open_questions]
        return "\n".join(lines) + "\n"


class ObjectiveLike(Protocol):
    @property
    def tests_passed(self) -> bool: ...
    @property
    def lint_passed(self) -> bool: ...
    @property
    def format_passed(self) -> bool: ...
    @property
    def types_passed(self) -> bool: ...
    @property
    def output(self) -> str: ...
    @property
    def details(self) -> dict[str, str]: ...


def synthetic_objective_findings(objective: ObjectiveLike) -> list[Finding]:
    """One `blocker` per failing objective check, id `F-OBJ-N`, with the
    check's output tail as the description (T-650)."""
    checks = (
        ("tests", objective.tests_passed),
        ("lint", objective.lint_passed),
        ("format", objective.format_passed),
        ("types", objective.types_passed),
    )
    findings: list[Finding] = []
    for name, passed in checks:
        if passed:
            continue
        tail = objective.details.get(name) or objective.output
        findings.append(
            Finding(
                id=f"F-OBJ-{len(findings) + 1}",
                severity="blocker",
                category="tests" if name == "tests" else "guidelines",
                location="",
                description=f"objective check '{name}' failed:\n{tail[-1500:]}",
                required_action=f"make the '{name}' check pass",
            )
        )
    return findings


def _extract_json_candidates(text: str) -> list[str]:
    """Candidates to try, in order: the whole text verbatim, then each
    fenced ```json block found within it (a model often wraps its answer
    in prose or markdown fencing despite being asked for JSON only)."""
    candidates = [text.strip()]
    candidates.extend(match.group(1).strip() for match in _JSON_FENCE_RE.finditer(text))
    return candidates


def _try_parse[T: BaseModel](text: str, model_cls: type[T]) -> tuple[T | None, str | None]:
    last_error: str | None = None
    for candidate in _extract_json_candidates(text):
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = str(exc)
            continue
        try:
            return model_cls.model_validate(data), None
        except ValidationError as exc:
            last_error = str(exc)
    return None, last_error


def parse_structured[T: BaseModel](
    text: str,
    model_cls: type[T],
    *,
    re_ask: Callable[[str], str] | None = None,
    task: str = "",
) -> T:
    """Parse and validate `text` against `model_cls`. If nothing in `text`
    validates and `re_ask` is given, ask once more before raising
    `UnusableAnswer` — one bounded retry, never an unbounded loop. The repeat
    request is a call of its own that knows nothing of the first one, so it
    carries the `task`, the expected format, the answer and the error."""
    parsed, error = _try_parse(text, model_cls)
    if parsed is not None:
        return parsed

    if re_ask is not None:
        schema = json.dumps(model_cls.model_json_schema())
        parts = [
            f"The original task:\n\n{task}" if task else "",
            f"Your previous response:\n\n{text}",
            f"Your previous response could not be parsed as valid {model_cls.__name__} "
            f"JSON ({error}).",
            f"The expected format, as a JSON schema:\n\n{schema}",
            "Respond again with exactly one JSON object matching the required schema — "
            "no prose, no fencing.",
        ]
        retry_text = re_ask("\n\n".join(part for part in parts if part))
        parsed, error = _try_parse(retry_text, model_cls)
        if parsed is not None:
            return parsed

    again = ", also after asking a second time" if re_ask is not None else ""
    raise UnusableAnswer(
        f"Claude's answer could not be read{again}. Details: could not parse a valid "
        f"{model_cls.__name__} from the model's response: {error}"
    )
