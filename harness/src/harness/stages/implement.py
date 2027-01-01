"""Stage 3 — implementation driver (concept §10): drive the coding agent
through the tickets in dependency order, gate each with the review gate
(T-200), retry-then-escalate on failure, journal everything, and close the
loop with a final acceptance pass against the original requirements.
"""

import asyncio
import contextlib
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from harness.adapters.coding import AgentResult, CodingAgentAdapter, InspectorAdapter
from harness.budget import BudgetGuard
from harness.completion import (
    basis_of,
    built_units,
    outdated_units,
    record_activated_tests,
    set_aside_tests,
    write_rounds_basis,
)
from harness.contracts import (
    DEFAULT_BLOCKING_SEVERITIES,
    CheckCommands,
    EscalationProposals,
    Finding,
    OpenQuestion,
    Proposal,
    ResolutionReport,
    ReviewFindings,
    Severity,
    parse_structured,
)
from harness.core.clock import Clock
from harness.core.errors import AgentCallFailed, BudgetExceeded, EscalationRequired, StageError
from harness.dag import (
    TicketNode,
    normalise_ticket_id,
    parallel_batches_grouped,
    topological_order_grouped,
)
from harness.drift import (
    DRIFT,
    decision_section,
    drift_proposals,
    is_open,
    latest_drift,
    without_accepted,
)
from harness.folder import ProjectFolder
from harness.freeze import FrozenSpecContent, is_stale, read_frozen
from harness.journal import (
    CLOSING_ACTIONS,
    FINAL_ACCEPTANCE_MARKER,
    AcceptanceBaseline,
    DecisionRecord,
    EscalationRecord,
    PendingMerge,
    ProgressEntry,
    archive_rounds,
    ask_old_answers_again,
    clear_kept_code,
    clear_pending_merge,
    clear_round_baseline,
    latest_archived_round,
    latest_escalation_for,
    latest_round,
    mark_session_rounds,
    read_kept_code,
    read_pending_merge,
    read_progress,
    read_round_baseline,
    read_rounds,
    record_decision,
    record_escalation,
    record_progress,
    record_round,
    resume_state,
    rounds_from_session,
    set_aside_count,
    write_acceptance_baseline,
    write_kept_code,
    write_round_baseline,
)
from harness.phases import DeferredTicket, deferred_tickets, epic_note, final_check_note
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.protected import Protected, guard_dir, is_link, real_files
from harness.sandbox import TIMEOUT_EXIT_CODE, Sandbox
from harness.stages.base import StageResult, declared_io_for
from harness.stages.requirements import parse_requirement_lines
from harness.stages.review import (
    GateResult,
    ObjectiveResult,
    ReviewerAdapter,
    clip_output,
    render_ledger,
    report_finding,
    run_epic_gate_checks,
    run_epic_review,
    run_objective_checks,
    run_review_gate,
)
from harness.tree import project_files
from harness.workspace import (
    PENDING_BRANCH_PREFIX,
    ProjectNotReady,
    Workspace,
    WorkspaceError,
    unit_slug,
)

_CONNECTIONS_LINE_RE = re.compile(r"-\s*(depends on|blocks)\s*:\s*(.*)", re.IGNORECASE)
_FILENAME_NUMBER_RE = re.compile(r"^(\d{3})")
# exactly `### Tests`: a `#### Tests` heading of the ticket's text is not it
_TESTS_SECTION_RE = re.compile(
    r"^###[ \t]*Tests[ \t]*$(.*?)(?=^##|\Z)", re.IGNORECASE | re.DOTALL | re.MULTILINE
)
_BULLET_LINE_RE = re.compile(r"^-\s*(.+)$")
_EPIC_SECTION_RE = re.compile(r"###\s*Epic\s*\n\s*(E\d{2})\b", re.IGNORECASE)
_EPIC_DEPS_RE = re.compile(r"-\s*depends on epics\s*:\s*(.*)", re.IGNORECASE)
_EPIC_ID_IN_TEXT_RE = re.compile(r"\bE\d{2}\b")
_EPIC_FILENAME_RE = re.compile(r"^(E\d{2})-")
_SECTION_RE = r"###\s*{name}\s*\n(.*?)(?=\n###\s|\Z)"
# how a merge-resolver escalation the harness answers itself is marked
_SUPERSEDED = "superseded:"
_REBUILD_NOTE = (
    "\n\n## Rebuild\nAn earlier build of this work may already be in the project. The "
    "text above is what counts now: keep what already satisfies it and change the rest. "
    "Code that already satisfies it needs no change."
)
_REBUILD_BASELINE_NOTE = (
    "This epic is being rebuilt and code from the earlier build may still be there, so "
    "tests of unchanged behaviour may pass already; that is not a finding.\n"
)


@dataclass(frozen=True)
class TicketSpec:
    id: str
    path: Path
    text: str
    depends_on: list[str]
    blocks: list[str]
    test_paths: list[str] = field(default_factory=list[str])
    epic: str = ""


@dataclass(frozen=True)
class EpicSpec:
    """An epic as read back from `spec/tickets/epics/E0N-<slug>.md` (T-640)."""

    id: str
    path: Path
    depends_on_epics: list[str]
    ticket_ids: list[str]
    scenarios: list[str]
    goal: str = ""
    text: str = ""
    requirement_ids: list[str] = field(default_factory=list[str])


def _parse_ids(raw: str) -> list[str]:
    """Normalise each Connections reference to this module's `T-NNN` id
    shape, regardless of how the ticket spells it (`010`, `T-010`,
    `010-slug`) — T-360. A reference to the overview (`000`) is dropped: it
    is never an implementable node in Stage 3's build order."""
    ids: list[str] = []
    for item in raw.split(","):
        if not item.strip():
            continue
        normalised = normalise_ticket_id(item)
        if normalised == "000":
            continue
        ids.append(f"T-{normalised}")
    return ids


def _parse_test_paths(text: str) -> list[str]:
    """Bullet-listed paths under a ticket's `### Tests` section (T-520) —
    the test files/dirs the review gate should run *for this ticket*
    instead of the whole suite. Optional: a ticket without this section
    falls back to the full suite for its own gate (unchanged v0 behaviour),
    but the final full-suite pass at the end of the stage always runs
    regardless."""
    # the last one: the harness writes its own after the ticket's text
    sections = _TESTS_SECTION_RE.findall(text)
    if not sections:
        return []
    paths: list[str] = []
    for line in sections[-1].splitlines():
        bullet_match = _BULLET_LINE_RE.match(line.strip())
        if bullet_match:
            paths.append(bullet_match.group(1).strip())
    return paths


def parse_ticket_file(path: Path, text: str) -> TicketSpec:
    """Derive a ticket's id from its filename (`0NN-*.md` -> `T-0NN`) and
    extract its Connections (`depends on` / `blocks`) and declared test
    scope (`### Tests`, T-520)."""
    match = _FILENAME_NUMBER_RE.match(path.stem)
    number = match.group(1) if match else path.stem[:3]
    depends_on: list[str] = []
    blocks: list[str] = []
    for line in text.splitlines():
        connection_match = _CONNECTIONS_LINE_RE.match(line.strip())
        if connection_match is None:
            continue
        kind, ids_text = connection_match.group(1).lower(), connection_match.group(2)
        if kind == "depends on":
            depends_on = _parse_ids(ids_text)
        elif kind == "blocks":
            blocks = _parse_ids(ids_text)
    epic_match = _EPIC_SECTION_RE.search(text)
    if epic_match is None:
        raise StageError(
            f"ticket file {path.name} has no `### Epic` section naming its epic (E01, ...) — "
            "regenerate Stage 2; there is no silent default (T-640)"
        )
    return TicketSpec(
        id=f"T-{number}",
        path=path,
        text=text,
        depends_on=depends_on,
        blocks=blocks,
        test_paths=_parse_test_paths(text),
        epic=epic_match.group(1).upper(),
    )


def _section(text: str, name: str) -> str:
    match = re.search(_SECTION_RE.format(name=name), text, re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else ""


def unit_bases(
    specs: dict[str, TicketSpec], epics: list[EpicSpec], unmarked: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The basis every unit's result must have been made from, and the one
    accepted from results written before the note about later phases (PBH-60).
    `epics` carry that note; `unmarked` is their text without it."""
    bases = {spec.id: basis_of(spec.text) for spec in specs.values()}
    plain = dict(bases)
    for epic in epics:
        texts = [specs[t].text for t in sorted(specs) if specs[t].epic == epic.id]
        bases[acceptance_unit_id(epic.id)] = basis_of(epic.text)
        bases[close_unit_id(epic.id)] = basis_of(epic.text, *texts)
        plain[acceptance_unit_id(epic.id)] = basis_of(unmarked[epic.id])
        plain[close_unit_id(epic.id)] = basis_of(unmarked[epic.id], *texts)
    bases[FINAL_ACCEPTANCE_MARKER] = basis_of(*sorted(bases.values()))
    plain[FINAL_ACCEPTANCE_MARKER] = basis_of(*sorted(plain.values()))
    return bases, plain


def current_unit_bases(folder: ProjectFolder) -> tuple[dict[str, str], dict[str, str]]:
    """`unit_bases` of the files as they are now; raises `StageError` for a
    ticket or epic file that cannot be read."""
    specs = {
        spec.id: spec
        for spec in (
            parse_ticket_file(p, folder.read_text(p) or "")
            for p in sorted(folder.spec_tickets_dir.glob("*.md"))
            if p.name != "000-overview.md"
        )
    }
    epics = [
        parse_epic_file(p, folder.read_text(p) or "")
        for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
    ]
    active = {spec.epic for spec in specs.values()}
    deferred = deferred_tickets(folder)
    return unit_bases(
        specs,
        [replace(e, text=e.text + epic_note(deferred, e.id)) for e in epics if e.id in active],
        {e.id: e.text for e in epics},
    )


def parse_epic_file(path: Path, text: str) -> EpicSpec:
    """Read an epic file: id (from the filename), `depends on epics`, the
    ticket ids listed under `### Tickets`, and the acceptance scenarios."""
    name_match = _EPIC_FILENAME_RE.match(path.name)
    if name_match is None:
        raise StageError(f"epic file {path.name} must be named E0N-<slug>.md")
    deps: list[str] = []
    for line in _section(text, "Depends on epics").splitlines():
        dep_match = _EPIC_DEPS_RE.match(line.strip())
        if dep_match:
            deps = _EPIC_ID_IN_TEXT_RE.findall(dep_match.group(1).upper())
    ticket_ids = [
        f"T-{normalise_ticket_id(bullet.group(1))}"
        for line in _section(text, "Tickets").splitlines()
        if (bullet := _BULLET_LINE_RE.match(line.strip()))
    ]
    scenarios = [
        bullet.group(1).strip()
        for line in _section(text, "Acceptance scenarios").splitlines()
        if (bullet := _BULLET_LINE_RE.match(line.strip()))
    ]
    return EpicSpec(
        id=name_match.group(1),
        path=path,
        depends_on_epics=deps,
        ticket_ids=ticket_ids,
        scenarios=scenarios,
        goal=_section(text, "Goal"),
        text=text,
        requirement_ids=[
            bullet.group(1).strip()
            for line in _section(text, "Requirements").splitlines()
            if (bullet := _BULLET_LINE_RE.match(line.strip()))
        ],
    )


# parallel sessions restore the same project files
_PROJECT_LOCK = threading.Lock()


def acceptance_unit_id(epic_id: str) -> str:
    return f"{epic_id}::acceptance-test"


def close_unit_id(epic_id: str) -> str:
    return f"{epic_id}::close"


def expand_units(grouped: list[tuple[str, list[str]]], *, acceptance_tests: bool) -> list[str]:
    """The unit ids in run order (T-670): per epic its acceptance-test unit
    (when enabled), its tickets, then its close gate."""
    units: list[str] = []
    for epic_id, ticket_ids in grouped:
        if acceptance_tests:
            units.append(acceptance_unit_id(epic_id))
        units.extend(ticket_ids)
        units.append(close_unit_id(epic_id))
    return units


def plan_build_order(specs: list[TicketSpec], epics: list[EpicSpec]) -> list[tuple[str, list[str]]]:
    """Epics in topological order of the epic DAG, tickets in topological
    order within each epic (T-640). A ticket naming an epic with no epic
    file is an error (`StageError`); a cyclic graph raises `DagCycleError`."""
    known = {epic.id for epic in epics}
    for spec in specs:
        if spec.epic not in known:
            raise StageError(
                f"ticket {spec.id} names epic {spec.epic!r}, but no such epic file exists "
                "under spec/tickets/epics/"
            )
    groups = {
        epic.id: [
            TicketNode(id=spec.id, depends_on=list(spec.depends_on), blocks=list(spec.blocks))
            for spec in specs
            if spec.epic == epic.id
        ]
        for epic in epics
    }
    return topological_order_grouped(
        groups, {epic.id: list(epic.depends_on_epics) for epic in epics}
    )


def plan_parallel_batches(
    specs: list[TicketSpec], epics: list[EpicSpec]
) -> list[tuple[str, list[list[str]]]]:
    """Per epic (in `plan_build_order`'s epic order), the waves of tickets that
    can run concurrently (PBH-5). Same errors as `plan_build_order`."""
    known = {epic.id for epic in epics}
    for spec in specs:
        if spec.epic not in known:
            raise StageError(
                f"ticket {spec.id} names epic {spec.epic!r}, but no such epic file exists "
                "under spec/tickets/epics/"
            )
    groups = {
        epic.id: [
            TicketNode(id=spec.id, depends_on=list(spec.depends_on), blocks=list(spec.blocks))
            for spec in specs
            if spec.epic == epic.id
        ]
        for epic in epics
    }
    return parallel_batches_grouped(
        groups, {epic.id: list(epic.depends_on_epics) for epic in epics}
    )


def snapshot_tree(root: Path) -> dict[Path, tuple[int, int]]:
    """path -> (mtime_ns, size) for every file of the project under `root`
    (T-520) — a before/after diff of this is how the reviewer learns exactly
    which files an agent call touched, instead of being told "everything in
    src/ changed" on every ticket regardless of what actually happened.
    Size is included alongside mtime because some filesystems' mtime
    resolution is too coarse to distinguish two writes within the same
    tick. What counts as the project's is `tree.project_files`."""
    if not root.is_dir():
        return {}
    snapshot: dict[Path, tuple[int, int]] = {}
    for path in project_files(root):
        try:
            stat = path.stat()
        except OSError:  # a link without a target, or gone meanwhile
            try:
                stat = path.lstat()
            except OSError:
                continue
        snapshot[path] = (stat.st_mtime_ns, stat.st_size)
    return snapshot


def diff_changed_paths(
    before: dict[Path, tuple[int, int]], after: dict[Path, tuple[int, int]]
) -> list[Path]:
    """The files added, changed or deleted between the two snapshots."""
    changed = {p for p, fingerprint in after.items() if before.get(p) != fingerprint}
    return sorted(changed | (before.keys() - after.keys()))


_FALLBACK_PROPOSALS = (
    (
        "Accept the implementer's arguments",
        "Close the listed findings in the implementer's favour; failed checks still have to pass.",
        "accept_argument",
    ),
    (
        "Waive the remaining findings",
        "Close the listed findings as waived; failed checks still have to pass.",
        "waive",
    ),
    (
        "Split the ticket",
        "Retry with the instruction to separate the contested part. The harness does not "
        "split the ticket itself.",
        "split_ticket",
    ),
    (
        "Retry with a different approach",
        "Restart the unit with a fresh cap and an explicit instruction to change approach.",
        "change_approach",
    ),
    (
        "Amend the acceptance criteria",
        "Retry with your clarification as a binding instruction. The harness does not change "
        "the ticket itself; edit the ticket file to change it.",
        "amend_criteria",
    ),
)


@dataclass(frozen=True)
class RoundContext:
    """What a unit's round>1 prompt builder receives."""

    round_number: int
    max_rounds: int
    ledger: str
    previous_report: str
    human_resolution: str | None


ReviewCallable = Callable[[int, ReviewFindings | None, str, list[Path], str | None], GateResult]


@dataclass(frozen=True)
class DialogueUnit:
    """Everything `_run_dialogue` needs about one unit (a ticket, or — T-670
    — an epic acceptance-test/close unit)."""

    unit_id: str
    ticket_text: str
    first_prompt: str
    round_prompt: Callable[[RoundContext], str]
    review: ReviewCallable
    escalation_kind: str = "review_exhausted"
    # directory whose changes are the unit's changed files (default `src/`)
    watch_dir: Path | None = None
    # findings the unit starts with (the epic gate's pre-check ledger)
    initial_ledger: ReviewFindings | None = None
    # the automated checks alone: whether they pass now (PBH-45)
    checks_pass: Callable[[], bool] | None = None


@dataclass(frozen=True)
class DialogueOutcome:
    report: ResolutionReport | None
    summary: str
    rounds: int


def _tamper_finding(changed: list[str]) -> Finding:
    """PBH-54: the implementer wrote where only the harness and the user may."""
    return Finding(
        id="F-OBJ-H1",
        severity="blocker",
        category="other",
        location=", ".join(changed[:10]),
        description=(
            f"the implementer changed {len(changed)} file(s) of the harness; the changes were "
            "undone (copies are under journal/reverted/)"
        ),
        required_action=(
            "do not write to the harness's files in spec/, to journal/, the config or the "
            "requirements"
        ),
    )


def _without_objective(ledger: ReviewFindings | None) -> ReviewFindings | None:
    """Drop the harness's own `F-OBJ-*` and `F-RPT-*` findings: they are
    created anew from the checks and report of each round, never carried over."""
    if ledger is None:
        return None
    kept = [f for f in ledger.findings if not f.id.startswith(("F-OBJ-", "F-RPT-"))]
    return ledger.model_copy(update={"findings": kept})


@dataclass
class ImplementStage:
    folder: ProjectFolder
    frozen_version: str
    clock: Clock
    sandbox: Sandbox
    reviewer: ReviewerAdapter
    max_review_rounds: int = 3
    blocking_severities: tuple[Severity, ...] = DEFAULT_BLOCKING_SEVERITIES
    # read-only agent used to write escalation proposals (T-660); `None` or
    # a failing/unparseable call falls back to the fixed proposal list
    proposals_inspector: InspectorAdapter | None = None
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    require_tests_green: bool = True
    require_llm_review: bool = True
    # write each epic's e2e acceptance tests first (T-670)
    epics_acceptance_tests: bool = True
    # concurrent implementation in git worktrees (PBH-2); off or 1 = sequential
    parallel_implementation_enabled: bool = False
    max_parallel_sessions: int = 1
    parallel_link_paths: tuple[str, ...] = ()
    # parallel mode: the run's budget guard (sessions reserve headroom before
    # they start) and the worst-case cost reserved per session (PBH-7)
    budget: BudgetGuard | None = None
    session_reserve_usd: float = 0.0
    # tells the user something while the stage runs
    notify: Callable[[str], None] = field(default=lambda _message: None)
    # files of the user's that may be uncommitted when parallel mode starts
    input_files: tuple[Path, ...] = ()
    # directory the agent works in when it is not the project root: one git
    # worktree per parallel session (PBH-6); journal/spec stay at the root
    work_root: Path | None = None
    # parallel mode: the worktree holds the escalated unit's code again (PBH-45)
    code_restored: bool = False
    # the accepted code no longer merges: the decision closes nothing
    restore_failed: bool = False
    # the guidelines' declared check commands, read from the frozen spec in
    # `run()` (T-700); `None` keeps the Python defaults
    _checks: CheckCommands | None = field(default=None, init=False, repr=False)
    # set in `run()` (PBH-38): units finished before, whose code may exist, and
    # the hash of the text each unit is made from
    _rebuilt: set[str] = field(default_factory=set[str], init=False, repr=False)
    # units whose escalated code is not in the project and is not coming back
    _code_elsewhere: set[str] = field(default_factory=set[str], init=False, repr=False)
    _bases: dict[str, str] = field(default_factory=dict[str, str], init=False, repr=False)
    _project_guard: Protected | None = field(default=None, init=False, repr=False)

    @property
    def parallel_active(self) -> bool:
        return self.parallel_implementation_enabled and self.max_parallel_sessions > 1

    def session_view(self, root: Path) -> "ImplementStage":
        """This stage working inside `root` — a parallel session's worktree
        (PBH-6): the sandbox, the agent's working directory and the reviewer
        are rooted there, while journal and spec writes still go to the
        project folder. Nothing is shared with the sequential path."""
        rooted = getattr(self.reviewer, "with_root", None)
        linked = self._linked_into(root)
        # an in-container reviewer needs the same mounts
        shared = {"read_only": linked} if linked else {}
        view = replace(
            self,
            sandbox=self.sandbox.for_root(root, read_only=linked),
            reviewer=rooted(root, **shared) if callable(rooted) else self.reviewer,
            work_root=root,
            parallel_implementation_enabled=False,
        )
        view._checks = self._checks  # pyright: ignore[reportPrivateUsage]
        view._rebuilt = self._rebuilt  # pyright: ignore[reportPrivateUsage]
        view._bases = self._bases  # pyright: ignore[reportPrivateUsage]
        view._project_guard = self._project_guard  # pyright: ignore[reportPrivateUsage]
        return view

    def _linked_into(self, worktree: Path) -> list[Path]:
        """The project's dependency directories that `worktree` links to. A
        container only sees them if they are mounted where the link points
        (PBH-58); Windows paths cannot be mounted that way."""
        project = self.folder.root.resolve()
        linked: list[Path] = []
        for entry in self.parallel_link_paths:
            source, link = project / entry, worktree / entry
            # only the link the harness made: an agent must not choose a mount
            if os.name != "nt" and link.is_symlink() and Path(os.readlink(link)) == source:
                linked.append(source)
        return linked

    @property
    def inputs(self) -> list[Path]:
        version_dir = self.folder.spec_lock_dir / self.frozen_version
        ticket_paths = sorted(
            p for p in self.folder.spec_tickets_dir.glob("*.md") if p.name != "000-overview.md"
        )
        return [
            version_dir / "concept.md",
            version_dir / "guidelines.md",
            version_dir / "requirements-normalised.md",
            self.folder.requirements_md,
            *ticket_paths,
            *sorted(self.folder.spec_tickets_epics_dir.glob("E*.md")),
        ]

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
            self.folder.journal_progress_md,
            self.folder.journal_progress_json,
        ]

    @property
    def _frozen_version_dir(self) -> Path:
        return self.folder.spec_lock_dir / self.frozen_version

    def _epic_file_path(self, epic_id: str) -> str:
        matches = sorted(self.folder.spec_tickets_epics_dir.glob(f"{epic_id}-*.md"))
        return str(matches[0]) if matches else f"(no epic file found for {epic_id})"

    def _pending_dir_text(self, epic_id: str) -> str:
        if not self.epics_acceptance_tests:
            return "(none — epic acceptance tests are disabled for this project)"
        return str(self.folder.spec_epic_acceptance_dir(epic_id))

    def _render_bootstrap(self, ticket_id: str, ticket_text: str, epic_id: str) -> str:
        return render_prompt(
            "implement_bootstrap",
            self.prompt_version,
            {
                "ticket_id": ticket_id,
                "ticket_text": ticket_text,
                "frozen_concept_path": str(self._frozen_version_dir / "concept.md"),
                "frozen_guidelines_path": str(self._frozen_version_dir / "guidelines.md"),
                "overview_path": str(self.folder.spec_tickets_dir / "000-overview.md"),
                "epic_file_path": self._epic_file_path(epic_id),
                "pending_acceptance_dir": self._pending_dir_text(epic_id),
            },
            template_dir=self.template_dir,
        )

    def _render_round(
        self, unit_id: str, ticket_text: str, context: RoundContext, epic_id: str
    ) -> str:
        prompt = render_prompt(
            "implement_round",
            self.prompt_version,
            {
                "ticket_id": unit_id,
                "ticket_text": ticket_text,
                "ledger": context.ledger,
                "previous_report": context.previous_report,
                "round_number": str(context.round_number),
                "max_rounds": str(context.max_rounds),
                "frozen_concept_path": str(self._frozen_version_dir / "concept.md"),
                "frozen_guidelines_path": str(self._frozen_version_dir / "guidelines.md"),
                "epic_file_path": self._epic_file_path(epic_id),
                "pending_acceptance_dir": self._pending_dir_text(epic_id),
            },
            template_dir=self.template_dir,
        )
        return self._with_human_resolution(prompt, context.human_resolution)

    @staticmethod
    def _with_human_resolution(prompt: str, resolution: str | None) -> str:
        if resolution is None:
            return prompt
        return (
            f"{prompt}\n\n## Human resolution for a previous escalation on this unit:\n{resolution}"
        )

    def _render_final_acceptance(
        self,
        requirements_text: str,
        frozen_concept: str,
        epics: list[EpicSpec],
        checklist: str = "",
    ) -> str:
        epics_text = (
            "\n".join(f"- {e.id}: {e.goal} ({len(e.scenarios)} scenario(s))" for e in epics)
            or "(none)"
        )
        return render_prompt(
            "final_acceptance",
            self.prompt_version,
            {
                "requirements": requirements_text,
                "requirement_checklist": checklist or "(no normalised requirements)",
                "frozen_concept": frozen_concept,
                "epics": epics_text,
            },
            template_dir=self.template_dir,
        )

    @staticmethod
    def _drift_question(context: str) -> str:
        return (
            f"{context}. Answer with `harness resolve --choose 1` (additional tickets), "
            "`--choose 2` (accept) or `--answer`."
        )

    def _drift_unsettled(self, drift: EscalationRecord | None) -> bool:
        """Older journals recorded the final check as done even when it found
        differences; such a record (no round) does not count then."""
        entries = [e for e in read_progress(self.folder) if e.ticket == FINAL_ACCEPTANCE_MARKER]
        return drift is not None and bool(entries) and entries[-1].rounds == 0

    def _final_acceptance(
        self,
        requirements_text: str,
        frozen: FrozenSpecContent,
        epics: list[EpicSpec],
        drift: EscalationRecord | None,
        deferred: list[DeferredTicket],
        later_requirements: set[str],
    ) -> list[str]:
        """The final check; returns the open question it raises, if any. It
        counts as done only when it passes."""
        folder = self.folder
        if self.require_tests_green:
            # T-520/T-670: the increment's regression net, run once —
            # the activated epic tests are part of the full suite.
            full_suite = run_objective_checks(self.sandbox, [], self._checks)
            if not full_suite.all_passed:
                raise StageError(
                    "final full-suite regression check failed after all epics closed:\n"
                    f"{full_suite.output}"
                )
        checklist = "\n".join(
            f"- {line.id} ({line.priority}): {line.text}"
            for line in parse_requirement_lines(frozen.requirements_text)
            if line.id not in later_requirements
        )
        prompt = (
            self._render_final_acceptance(requirements_text, frozen.concept_text, epics, checklist)
            + final_check_note(deferred)
            + decision_section(drift)
        )
        # read-only: validating the assembled implementation is a judgment
        # call, not an edit — uses the reviewer path (T-410), never the
        # write-capable implementer.
        verdict = self.reviewer.review(
            FINAL_ACCEPTANCE_MARKER, [folder.src_dir], frozen.concept_text, "", prompt
        )
        ledger = verdict.findings
        if later_requirements:
            now = [f for f in ledger.findings if f.location not in later_requirements]
            if now != ledger.findings:
                ledger = ledger.model_copy(update={"findings": now})
                if not self._blocking(now):
                    ledger = ledger.model_copy(update={"verdict": "pass"})
        if drift is not None and drift.closed:
            findings = without_accepted(ledger.findings, drift.closed)
            if findings != ledger.findings:
                ledger = ledger.model_copy(update={"findings": findings})
                if not self._blocking(findings):
                    ledger = ledger.model_copy(update={"verdict": "pass"})
        ledger = ledger.validate_verdict(self.blocking_severities)
        summary = "; ".join(f.render() for f in ledger.unresolved()) or "no drift found"
        if ledger.verdict == "pass":
            record_progress(
                folder,
                ProgressEntry(
                    timestamp=self.clock.now(),
                    ticket=FINAL_ACCEPTANCE_MARKER,
                    summary=summary,
                    frozen_version=self.frozen_version,
                    basis=self._bases[FINAL_ACCEPTANCE_MARKER],
                    rounds=1,
                ),
            )
            return []
        context = f"final acceptance pass found drift: {summary}"
        record_escalation(
            folder,
            EscalationRecord(
                timestamp=self.clock.now(),
                kind=DRIFT,
                ticket=None,
                context=context,
                ledger=ledger.unresolved(),
                proposals=drift_proposals(ledger.unresolved()),
            ),
        )
        return [self._drift_question(context)]

    # -- the review dialogue -------------------------------------------------

    def _gate_review(self, unit_id: str, ticket_text: str, test_paths: list[str]) -> ReviewCallable:
        """The objective-checks + reviewer gate of a ticket-like unit."""

        def review(
            round_number: int,
            prior: ReviewFindings | None,
            report_md: str,
            changed: list[Path],
            decision: str | None,
        ) -> GateResult:
            return asyncio.run(
                run_review_gate(
                    ticket_id=unit_id,
                    ticket_text=ticket_text,
                    test_paths=test_paths,
                    changed_paths=changed,
                    sandbox=self.sandbox,
                    adapter=self.reviewer,
                    prompt_version=self.prompt_version,
                    template_dir=self.template_dir,
                    require_tests_green=self.require_tests_green,
                    require_llm_review=self.require_llm_review,
                    concept_path=str(self._frozen_version_dir / "concept.md"),
                    guidelines_path=str(self._frozen_version_dir / "guidelines.md"),
                    round_number=round_number,
                    prior_findings=prior,
                    resolution_report=report_md,
                    blocking_severities=set(self.blocking_severities),
                    checks=self._checks,
                    decision=decision,
                )
            )

        return review

    def _ticket_unit(self, spec: TicketSpec, human_resolution: str | None) -> DialogueUnit:
        note = _REBUILD_NOTE if spec.id in self._rebuilt else ""
        review = self._gate_review(spec.id, spec.text + note, spec.test_paths)

        first_prompt = self._with_human_resolution(
            self._render_bootstrap(spec.id, spec.text, spec.epic) + note, human_resolution
        )
        return DialogueUnit(
            unit_id=spec.id,
            ticket_text=spec.text,
            first_prompt=first_prompt,
            round_prompt=lambda ctx: self._render_round(spec.id, spec.text, ctx, spec.epic),
            review=review,
            checks_pass=lambda: (
                not self.require_tests_green
                or run_objective_checks(self.sandbox, spec.test_paths, self._checks).all_passed
            ),
        )

    def _escalate_ambiguity(
        self,
        unit: DialogueUnit,
        questions: list[OpenQuestion],
        prior: ReviewFindings | None,
        answered: EscalationRecord | None,
    ) -> None:
        asked = "; ".join(q.question for q in questions)
        context = f"the implementer raised open question(s) before review: {asked}"
        if prior is None and answered is not None and self._still_holds(unit.unit_id, answered):
            # asked in the first round after an answer: what was open still is
            prior = ReviewFindings(
                verdict="changes_requested", findings=self._decided_ledger(answered)
            )
        unresolved = prior.unresolved() if prior else []
        record_escalation(
            self.folder,
            EscalationRecord(
                timestamp=self.clock.now(),
                kind="ambiguity",
                ticket=unit.unit_id,
                context=context,
                basis=self._decision_key(unit.unit_id),
                questions=questions,
                ledger=unresolved,
                carry_findings=bool(self._blocking(unresolved)),
            ),
        )
        choose = (
            " (or `--choose N`, once per question, for a proposed answer)"
            if any(q.options for q in questions)
            else ""
        )
        raise EscalationRequired(
            f"{unit.unit_id} raised open question(s); answer them with "
            f"`harness resolve --ticket {unit.unit_id} --answer ...`{choose} before running again: "
            + asked
        )

    def _proposals(
        self, unit: DialogueUnit, ledger: ReviewFindings, last_report: str
    ) -> list[Proposal]:
        if self.proposals_inspector is not None:
            prompt = render_prompt(
                "review_proposals",
                self.prompt_version,
                {
                    "ticket_text": unit.ticket_text,
                    "ledger": render_ledger(ledger),
                    "last_report": last_report or "(no report)",
                },
                template_dir=self.template_dir,
            )
            try:
                result = self.proposals_inspector.inspect(prompt)
                return parse_structured(result.summary, EscalationProposals).proposals
            except (AgentCallFailed, BudgetExceeded, StageError):
                pass  # the escalation is recorded with the standard proposals
        open_ids = [f.id for f in ledger.unresolved()]
        return [
            Proposal(
                id=i,
                title=title,
                description=text,
                action=action,  # type: ignore[arg-type]  # fixed literals
                finding_ids=open_ids,
                recommended=action == "change_approach",
            )
            for i, (title, text, action) in enumerate(_FALLBACK_PROPOSALS, 1)
        ]

    def _stop_for_unverifiable_findings(
        self,
        unit_id: str,
        kind: str,
        prior: ReviewFindings | None,
        escalation: EscalationRecord | None,
    ) -> None:
        """With the LLM review switched off nothing can verify a finding of an
        earlier round, so an open blocking one stops the unit until the user
        closes it (PBH-74). `prior` is the ledger the next round starts from;
        after an answer, which starts the rounds over, the escalated one."""
        if self.require_llm_review:
            return
        if prior is not None:
            findings = prior.findings
        elif self._still_holds(unit_id, escalation):
            assert escalation is not None
            findings = self._decided_ledger(escalation)
        else:
            return
        # findings about failed checks and reports are found out anew
        carried = [
            f for f in findings if f.is_unresolved and not f.id.startswith(("F-OBJ-", "F-RPT-"))
        ]
        if not self._blocking(carried):
            if carried:
                self.notify(
                    f"{unit_id}: the LLM review is switched off; open finding(s) that do not "
                    f"block are left as they are: {'; '.join(f.render() for f in carried)}"
                )
            return
        context = (
            f"{unit_id}: implementation.review.require_llm_review is false, but {len(carried)} "
            "finding(s) of earlier review rounds are still open and nothing can verify them. "
            "Close them by picking a proposal, or set require_llm_review: true, answer this "
            "escalation and run again"
        )
        ids = [f.id for f in carried]
        self._forget_replaced_code(unit_id)
        record_escalation(
            self.folder,
            EscalationRecord(
                timestamp=self.clock.now(),
                kind=kind,
                ticket=unit_id,
                context=context,
                ledger=carried,
                proposals=[
                    Proposal(id=i, title=title, description=text, action=action, finding_ids=ids)  # type: ignore[arg-type]  # fixed literals
                    for i, (title, text, action) in enumerate(_FALLBACK_PROPOSALS, 1)
                    if action in CLOSING_ACTIONS
                ],
                basis=self._decision_key(unit_id),
                carry_findings=True,
            ),
            keep_closed=not self.restore_failed,
        )
        raise EscalationRequired(context)

    def _still_holds(self, unit_id: str, escalation: EscalationRecord | None) -> bool:
        """Whether the findings of an answered escalation are still the unit's
        open ones: about the same work, and no later round has passed it."""
        if escalation is None or unit_id.endswith("::merge"):
            return False
        if escalation.basis not in (None, self._decision_key(unit_id)):
            return False
        last = latest_archived_round(self.folder, unit_id)
        return last is None or last.verdict != "pass"

    def _tell_of_dropped_findings(self, merge_unit: str) -> None:
        last = latest_round(self.folder, merge_unit)
        if self.require_llm_review or last is None or not last.findings.unresolved():
            return
        self.notify(
            f"{merge_unit}: the interrupted merge starts over; with the LLM review switched off "
            "these findings about it are not checked again: "
            + "; ".join(f.render() for f in last.findings.unresolved())
        )

    def _stop_before_dropping_findings(self, ticket: str) -> None:
        """A parallel run starts an interrupted unit over, without the rounds.
        With the LLM review off their open findings would be gone for good, so
        they are escalated first (PBH-74)."""
        last = latest_round(self.folder, ticket)
        own = latest_escalation_for(self.folder, ticket)
        if last is None or (own is not None and own.resolution is None):
            return
        with contextlib.suppress(EscalationRequired):  # its worker raises it again
            try:
                self._stop_for_unverifiable_findings(
                    ticket, "review_exhausted", last.findings, None
                )
            except EscalationRequired:
                # the newest work is gone with its session: an older kept
                # attempt must not be taken for it
                clear_kept_code(self.folder, ticket)
                raise

    def _run_dialogue(self, adapter: CodingAgentAdapter, unit: DialogueUnit) -> DialogueOutcome:
        """Bounded implementer <-> reviewer rounds for one unit (concept
        §10.3-§10.4): fresh IA and RA processes every round, the round
        artifacts under `journal/` as the memory; crash-resumable."""
        escalation = latest_escalation_for(self.folder, unit.unit_id)
        if escalation is not None and escalation.resolution is None:
            # T-530: never silently re-attempt a unit with an unresolved escalation
            raise EscalationRequired(
                f"{unit.unit_id} has an open escalation from a previous run; resolve it with "
                f"`harness resolve --ticket {unit.unit_id} --answer ...` (or `--choose N`) "
                f"before running again: {escalation.context}"
            )
        escalation = self._decision_for(unit.unit_id, escalation)
        human_resolution = escalation.resolution if escalation is not None else None
        closed = {} if self.restore_failed else self._closed_findings(escalation)

        prior: ReviewFindings | None = unit.initial_ledger
        if prior is None and closed and escalation is not None:
            prior = ReviewFindings(
                round=0,
                verdict="changes_requested",
                findings=self._decided_ledger(escalation),
            )
        carried_note = ""
        if (
            unit.initial_ledger is None  # else a first check has judged them already
            and escalation is not None
            and escalation.carry_findings
            and self._still_holds(unit.unit_id, escalation)
        ):
            prior = ReviewFindings(
                round=0,
                verdict="changes_requested",
                findings=self._decided_ledger(escalation),
            )
            carried_note = "\n\n## Open findings of earlier review rounds\n" + render_ledger(
                prior.model_copy(update={"findings": prior.unresolved()})
            )
        previous_report: ResolutionReport | None = None
        round_number = 1
        done = read_rounds(self.folder, unit.unit_id)
        if done:
            last = latest_round(self.folder, unit.unit_id)
            assert last is not None
            prior, previous_report, round_number = last.findings, last.report, last.round + 1
            if last.findings.verdict == "pass":
                summary = last.report.summary if last.report else last.findings.summary
                return DialogueOutcome(last.report, summary, last.round)
        elif escalation is not None and self._settles(escalation):
            finished = self._finish_on_decision(unit, escalation)
            if finished is not None:
                return finished

        self._stop_for_unverifiable_findings(unit.unit_id, unit.escalation_kind, prior, escalation)
        agent_summary = ""
        while round_number <= self.max_review_rounds:
            if round_number == 1:
                prompt = unit.first_prompt + carried_note
            else:
                prompt = unit.round_prompt(
                    RoundContext(
                        round_number=round_number,
                        max_rounds=self.max_review_rounds,
                        ledger=render_ledger(
                            prior.model_copy(update={"findings": prior.unresolved()})
                            if prior
                            else None
                        ),
                        previous_report=previous_report.render() if previous_report else "(none)",
                        human_resolution=human_resolution,
                    )
                )
            workdir = self.work_root or self.folder.root
            if self.work_root is not None:
                # the prompt names project paths (frozen spec, epic file);
                # point them at this session's checkout of the same files
                prompt = prompt.replace(str(self.folder.root), str(self.work_root))
            watched = unit.watch_dir or workdir
            before = self._round_baseline(unit.unit_id, watched)
            agent_result, tampered = self._guarded_call(
                adapter, unit, workdir, prompt, round_number
            )
            if not agent_result.success:
                # PBH-42: a failed call is not a piece of work to review
                raise AgentCallFailed(
                    f"{unit.unit_id}: the implementer call failed: {agent_result.summary}"
                )
            changed = diff_changed_paths(before, snapshot_tree(watched))
            agent_summary = agent_result.summary

            report: ResolutionReport | None
            try:
                report = parse_structured(agent_result.summary, ResolutionReport).model_copy(
                    update={"round": round_number}
                )
                report = report.validate_against(prior)
            except StageError:
                report = None  # no re-ask process for agent output (000-overview §6)
            if report is not None:
                for decision in report.decisions:
                    record_decision(
                        self.folder,
                        DecisionRecord(
                            timestamp=self.clock.now(),
                            ticket=unit.unit_id,
                            conflict=decision.conflict,
                            resolution=decision.resolution,
                            reasoning=decision.reasoning,
                        ),
                    )
                if report.open_questions:
                    self._escalate_ambiguity(unit, report.open_questions, prior, escalation)

            for_review = _without_objective(prior)
            rpt_findings: list[Finding] = []
            if report is None:
                rpt_findings = [
                    report_finding(
                        round_number,
                        "the implementer produced no valid ResolutionReport this round",
                    )
                ]
                for_review = (
                    for_review
                    or ReviewFindings(round=round_number - 1, verdict="changes_requested")
                ).model_copy(
                    update={
                        "findings": [*(for_review.findings if for_review else []), *rpt_findings]
                    }
                )
            gate = unit.review(
                round_number,
                for_review,
                report.render() if report else "(no report)",
                changed,
                human_resolution,
            )
            ledger = gate.findings or ReviewFindings(
                round=round_number, verdict="pass" if gate.passed else "changes_requested"
            )
            if gate.llm_verdict is None and prior is not None and not gate.passed:
                # objective red, no reviewer turn: keep the prior findings and
                # attach the fresh synthetic F-OBJ blockers
                kept = _without_objective(for_review)
                ledger = ledger.model_copy(
                    update={"findings": [*(kept.findings if kept else []), *ledger.findings]}
                )
            elif rpt_findings and not any(f.id == rpt_findings[0].id for f in ledger.findings):
                ledger = ledger.model_copy(update={"findings": [*ledger.findings, *rpt_findings]})
            ledger, passed = self._apply_closed(
                ledger.model_copy(update={"round": round_number}), gate, closed
            )
            if not self.require_llm_review and prior is not None:
                # no reviewer says anything about them: open ones that do not
                # block stay in the ledger (PBH-74)
                listed = {f.id for f in ledger.findings}
                left = [
                    f
                    for f in prior.unresolved()
                    if f.id not in listed and not f.id.startswith(("F-OBJ-", "F-RPT-"))
                ]
                ledger = ledger.model_copy(update={"findings": [*left, *ledger.findings]})
            ledger = ledger.validate_verdict(self.blocking_severities)
            if tampered:
                passed = False
                ledger = ledger.model_copy(
                    update={
                        "verdict": "changes_requested",
                        "findings": [*ledger.findings, _tamper_finding(tampered)],
                    }
                )
            if unit.unit_id in self._bases:
                write_rounds_basis(self.folder, unit.unit_id, self._bases[unit.unit_id])
            record_round(self.folder, unit.unit_id, round_number, report, ledger)
            mark_session_rounds(self.folder, unit.unit_id, self.work_root is not None)
            if self.work_root is None:
                # this work is in the project: a parallel run's code is outdated
                clear_kept_code(self.folder, unit.unit_id)
            clear_round_baseline(self.folder, unit.unit_id)

            if passed and ledger.verdict == "pass":
                summary = (report.summary if report else "") or agent_summary
                return DialogueOutcome(report, summary, round_number)
            prior, previous_report = ledger, report
            round_number += 1

        assert prior is not None
        proposals = self._proposals(
            unit, prior, previous_report.render() if previous_report else ""
        )
        # before the record: a kill in between must not leave a new question
        # with the replaced code behind it
        self._forget_replaced_code(unit.unit_id)
        record_escalation(
            self.folder,
            EscalationRecord(
                timestamp=self.clock.now(),
                kind=unit.escalation_kind,
                ticket=unit.unit_id,
                context=(
                    f"{unit.unit_id} did not pass review within {self.max_review_rounds} "
                    f"round(s); {len(prior.unresolved())} unresolved finding(s)"
                ),
                ledger=prior.unresolved(),
                proposals=proposals,
                closed=list(closed.values()),
                basis=self._decision_key(unit.unit_id),
            ),
            keep_closed=not self.restore_failed,
        )
        raise EscalationRequired(
            f"{unit.unit_id} failed review after {self.max_review_rounds} round(s); escalating "
            f"to the user. Unresolved: {[f.render() for f in prior.unresolved()]}. "
            "Pick a proposal with `harness resolve --choose N`."
        )

    def _forget_replaced_code(self, unit_id: str) -> None:
        """A session that did not start from the kept code is escalated: a later
        decision is about its attempt, also if it changed nothing. The older
        attempt's branch stays."""
        if self.work_root is not None and not self.code_restored:
            clear_kept_code(self.folder, unit_id)

    def _decision_for(self, unit_id: str, own: EscalationRecord | None) -> EscalationRecord | None:
        """The answered escalation whose decision holds for `unit_id`: its own,
        or for resolving a ticket's merge, the ticket's."""
        answer = own.resolution if own is not None else None
        if answer is not None and not answer.startswith(_SUPERSEDED):
            return own
        if not unit_id.endswith("::merge"):
            return None
        ticket = latest_escalation_for(self.folder, unit_id.removesuffix("::merge"))
        return ticket if ticket is not None and ticket.resolution is not None else None

    def _decision_key(self, unit_id: str) -> str:
        basis = self._bases.get(unit_id.removesuffix("::merge"))
        return f"{basis}:{set_aside_count(self.folder)}"

    def _closed_findings(self, escalation: EscalationRecord | None) -> dict[str, Finding]:
        """What the user closed, if the work it was about is still the same: a
        changed or rebuilt unit starts with nothing closed."""
        if escalation is None or escalation.ticket is None:
            return {}
        if escalation.basis not in (None, self._decision_key(escalation.ticket)):
            return {}
        return {f.id: f for f in escalation.closed}

    def _apply_closed(
        self, ledger: ReviewFindings, gate: GateResult, closed: dict[str, Finding]
    ) -> tuple[ReviewFindings, bool]:
        """What the user closed stays closed, whatever the reviewer says (PBH-45).
        Returns the ledger and whether the gate passed."""
        reopened = [f for f in ledger.unresolved() if f.id in closed]
        if not reopened:
            return ledger, gate.passed
        ledger = ledger.model_copy(
            update={"findings": [closed.get(f.id, f) for f in ledger.findings]}
        )
        if not gate.objective.all_passed or self._blocking(ledger.findings):
            return ledger, gate.passed
        return ledger.model_copy(update={"verdict": "pass"}), True

    def _blocking(self, findings: list[Finding]) -> list[Finding]:
        return [f for f in findings if f.is_unresolved and f.severity in self.blocking_severities]

    @staticmethod
    def _decided_ledger(escalation: EscalationRecord) -> list[Finding]:
        """The escalated findings with the user's closures applied, without the
        harness's own, which are found out anew."""
        findings = {f.id: f for f in escalation.ledger}
        findings.update({f.id: f for f in escalation.closed})
        return [f for f in findings.values() if not f.id.startswith(("F-OBJ-", "F-RPT-"))]

    def _settles(self, escalation: EscalationRecord) -> bool:
        """Whether the user's decision leaves nothing for another round: it
        closed findings and no blocking one is left. Not in a parallel session,
        whose worktree starts again without the escalated code."""
        chosen = escalation.chosen
        return (
            (self.work_root is None or self.code_restored)
            and escalation.ticket not in self._code_elsewhere
            and bool(self._closed_findings(escalation))
            and chosen is not None
            and chosen.action in CLOSING_ACTIONS
            and any(f.id in chosen.finding_ids for f in escalation.closed)
            and not self._blocking(self._decided_ledger(escalation))
        )

    def _finish_on_decision(
        self, unit: DialogueUnit, escalation: EscalationRecord
    ) -> DialogueOutcome | None:
        """Finish the unit without another round, if the checks pass."""
        if unit.checks_pass is None or not unit.checks_pass():
            return None
        summary = f"finished on the user's decision: {escalation.resolution}"
        ledger = ReviewFindings(
            round=1, verdict="pass", findings=self._decided_ledger(escalation), summary=summary
        )
        if unit.unit_id in self._bases:
            write_rounds_basis(self.folder, unit.unit_id, self._bases[unit.unit_id])
        record_round(self.folder, unit.unit_id, 1, None, ledger)
        return DialogueOutcome(None, summary, 1)

    def _guarded_call(
        self,
        adapter: CodingAgentAdapter,
        unit: DialogueUnit,
        workdir: Path,
        prompt: str,
        round_number: int,
    ) -> tuple[AgentResult, list[str]]:
        """The implementer call, and which files of the harness it changed;
        those changes are undone (PBH-54), also when the call fails."""
        protected = Protected.take(workdir, unit.watch_dir)
        # a session's worktree is thrown away after a kill, the project is not
        record = None
        if workdir == self.folder.root:
            record = guard_dir(workdir) / f"call-{unit_slug(unit.unit_id)}.json"
            self._persist(protected, record)
        tampered: list[str] = []
        try:
            result = adapter.run(workdir, prompt, self.sandbox)
        finally:
            # copies are kept at the project: a session's worktree is removed later
            keep = self.folder.journal_dir / "reverted" / unit_slug(unit.unit_id)
            tampered.extend(protected.restore(keep / f"round-{round_number}"))
            if record is not None:
                record.unlink(missing_ok=True)
            # which session wrote there cannot be told, so no unit is blamed
            self._tell_of_project_changes()
        return result, tampered

    def _persist(self, protected: Protected, record: Path) -> None:
        try:
            protected.persist(record)
        except OSError as exc:
            self.notify(
                f"warning: {record} cannot be written ({exc.strerror}); changes to the harness "
                "files would not be noticed if the run is killed during a call"
            )

    def guard_project(self) -> None:
        """While parallel sessions work in worktrees, the project's spec and
        input files must stay as they are (PBH-70)."""
        self._project_guard = Protected.take(self.folder.root, dirs=("spec",))
        self._persist(self._project_guard, guard_dir(self.folder.root) / "parallel.json")

    def _tell_of_project_changes(self) -> None:
        if self._project_guard is None:
            return
        with _PROJECT_LOCK:
            changed = self._project_guard.restore(self.folder.journal_dir / "reverted" / "project")
        if changed:
            self.notify(
                "changes to the project's harness files while the parallel sessions ran were "
                f"undone, copies are in journal/reverted/: {', '.join(changed)}"
            )

    def release_project(self) -> None:
        self._tell_of_project_changes()
        self._project_guard = None
        (guard_dir(self.folder.root) / "parallel.json").unlink(missing_ok=True)

    def _round_baseline(self, unit_id: str, watched: Path) -> dict[Path, tuple[int, int]]:
        """The snapshot to diff this round against: the one of the interrupted
        attempt of the same round, if there was one (PBH-42)."""
        stored = read_round_baseline(self.folder, unit_id)
        if stored is not None:
            return {watched / name: state for name, state in stored.items()}
        snapshot = snapshot_tree(watched)
        write_round_baseline(
            self.folder,
            unit_id,
            {path.relative_to(watched).as_posix(): state for path, state in snapshot.items()},
        )
        return snapshot

    # -- epic units (T-670) --------------------------------------------------

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.folder.root).as_posix()

    def _review_epic(
        self,
        *,
        mode: str,
        unit_id: str,
        epic: EpicSpec,
        unit_context: str,
        changed_paths: list[Path],
        objective: ObjectiveResult,
        round_number: int,
        prior: ReviewFindings | None,
        report_md: str,
        extra_findings: list[Finding] | None = None,
        decision: str | None = None,
    ) -> GateResult:
        return asyncio.run(
            run_epic_review(
                mode=mode,
                unit_id=unit_id,
                epic_text=epic.text,
                unit_context=unit_context,
                changed_paths=changed_paths,
                objective=objective,
                adapter=self.reviewer,
                prompt_version=self.prompt_version,
                template_dir=self.template_dir,
                require_llm_review=self.require_llm_review,
                concept_path=str(self._frozen_version_dir / "concept.md"),
                guidelines_path=str(self._frozen_version_dir / "guidelines.md"),
                round_number=round_number,
                prior_findings=prior,
                resolution_report=report_md,
                blocking_severities=set(self.blocking_severities),
                extra_findings=extra_findings,
                decision=decision,
            )
        )

    def _acceptance_objective(self, epic: EpicSpec) -> tuple[ObjectiveResult, list[Finding]]:
        """`ruff check` on the pending tests (syntax/style only — never
        pyright, never a green run) plus the one baseline run, recorded in
        the journal. A green baseline is a `major` finding."""
        pending = self.folder.spec_epic_acceptance_dir(epic.id)
        files = [p for p in real_files(pending) if p.suffix == ".py"]
        if not files:
            missing = f"no acceptance test files were found under {self._rel(pending)}"
            return (
                ObjectiveResult(
                    tests_passed=False,
                    lint_passed=True,
                    format_passed=True,
                    types_passed=True,
                    output=missing,
                    details={"tests": missing},
                ),
                [],
            )
        rel = self._rel(pending)
        checks = self._checks
        if checks is None:
            lint = self.sandbox.run(["ruff", "check", rel])
            lint_output = f"$ ruff check {rel}\n{clip_output(lint.stdout, lint.stderr)}"
            lint_exit = lint.exit_code
            lint_details = clip_output(lint.stdout, lint.stderr)
            baseline_command = ["pytest", rel]
        else:
            # a declared toolchain has no path-scoped lint command to run
            lint_output = "(lint of the pending tests: not declared)"
            lint_exit = 0
            lint_details = ""
            baseline_command = [*(checks.e2e_test or checks.test)]
            if not checks.e2e_test and checks.test_scope_style == "append_paths":
                baseline_command.append(rel)
        baseline = self.sandbox.run(baseline_command)
        # PBH-40: red means that tests ran and failed. pytest says so with exit
        # code 1; other tools only give zero / non-zero.
        is_pytest = any(Path(part).name in ("pytest", "py.test") for part in baseline_command)
        timed_out = baseline.exit_code == TIMEOUT_EXIT_CODE
        expected_red = (
            baseline.exit_code == 1 if is_pytest else baseline.exit_code != 0 and not timed_out
        )
        if expected_red:
            baseline_state = "red, as expected"
        elif baseline.exit_code == 0:
            baseline_state = "GREEN"
        else:
            baseline_state = f"tests did not run, exit code {baseline.exit_code}"
        tail = (baseline.stdout + baseline.stderr)[-1500:]
        write_acceptance_baseline(
            self.folder,
            AcceptanceBaseline(epic=epic.id, expected_red=expected_red, output_tail=tail),
        )
        objective = ObjectiveResult(
            tests_passed=True,
            lint_passed=lint_exit == 0,
            format_passed=True,
            types_passed=True,
            output=(
                f"{lint_output}\n$ {' '.join(baseline_command)}  "
                f"(baseline: {baseline_state})\n{tail}"
            ),
            details={"lint": lint_details},
        )
        extra: list[Finding] = []
        if not expected_red and baseline.exit_code != 0:
            extra.append(
                Finding(
                    id="F-OBJ-B1",
                    severity="major",
                    category="tests",
                    location=rel,
                    description=(
                        f"the acceptance tests did not run (exit code {baseline.exit_code}: "
                        f"{'time limit' if timed_out else 'collection error or no tests'}), "
                        "so they are not a red baseline:\n"
                        f"{tail}"
                    ),
                    required_action=(
                        "make every test run and fail; import the code under test inside "
                        "the test functions"
                    ),
                )
            )
        elif not expected_red and acceptance_unit_id(epic.id) not in self._rebuilt:
            extra.append(
                Finding(
                    id="F-OBJ-B1",
                    severity="major",
                    category="tests",
                    location=rel,
                    description=(
                        "the acceptance test does not test the epic: it passes before any of "
                        "the epic's code exists"
                    ),
                    required_action="make the tests fail until the epic's capability is built",
                )
            )
        return objective, extra

    def _acceptance_unit(self, epic: EpicSpec, human_resolution: str | None) -> DialogueUnit:
        pending = self.folder.spec_epic_acceptance_dir(epic.id)
        unit_id = acceptance_unit_id(epic.id)

        def review(
            round_number: int,
            prior: ReviewFindings | None,
            report_md: str,
            changed: list[Path],
            decision: str | None,
        ) -> GateResult:
            objective, extra = self._acceptance_objective(epic)
            context = (
                f"Pending acceptance tests directory: {self._rel(pending)}\n"
                f"Scenarios to cover: {len(epic.scenarios)}\n"
                f"{_REBUILD_BASELINE_NOTE if unit_id in self._rebuilt else ''}"
                "Baseline run (the tests must fail before the epic's code exists):\n"
                f"{objective.output}"
            )
            return self._review_epic(
                mode="acceptance-test",
                unit_id=unit_id,
                epic=epic,
                unit_context=context,
                changed_paths=changed or [p for p in real_files(pending) if p.suffix == ".py"],
                objective=objective,
                round_number=round_number,
                prior=prior,
                report_md=report_md,
                extra_findings=extra,
                decision=decision,
            )

        def checks_pass() -> bool:
            objective, extra = self._acceptance_objective(epic)
            return objective.all_passed and not extra

        first_prompt = render_prompt(
            "epic_acceptance_test_write",
            self.prompt_version,
            {
                "epic_id": epic.id,
                "epic_text": epic.text,
                "pending_dir": str(pending),
                "project_state_path": str(self._frozen_version_dir / "project-state.md"),
                "overview_path": str(self.folder.spec_tickets_dir / "000-overview.md"),
                "frozen_concept_path": str(self._frozen_version_dir / "concept.md"),
                "frozen_guidelines_path": str(self._frozen_version_dir / "guidelines.md"),
            },
            template_dir=self.template_dir,
        )
        if unit_id in self._rebuilt:
            first_prompt += f"\n\n## Rebuild\n{_REBUILD_BASELINE_NOTE}"
        return DialogueUnit(
            unit_id=unit_id,
            ticket_text=epic.text,
            first_prompt=self._with_human_resolution(first_prompt, human_resolution),
            round_prompt=lambda ctx: self._render_round(unit_id, epic.text, ctx, epic.id),
            review=review,
            checks_pass=checks_pass,
            watch_dir=pending,
        )

    def _activate_acceptance_tests(self, epic: EpicSpec) -> None:
        """Move the pending tests into `tests/e2e/<epic>/` (idempotent: a
        no-op once moved or when the epic has none)."""
        pending = self.folder.spec_epic_acceptance_dir(epic.id)
        if not self.epics_acceptance_tests or not pending.is_dir() or is_link(pending):
            return
        target_root = self.folder.tests_e2e_dir(epic.id)
        sources = real_files(pending)
        record_activated_tests(
            self.folder, epic.id, [target_root / p.relative_to(pending) for p in sources]
        )
        for source in sources:
            target = target_root / source.relative_to(pending)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
        directories = [Path(current) for current, _, _ in os.walk(pending)]
        for directory in sorted(directories[1:], reverse=True):
            if not is_link(directory) and not any(directory.iterdir()):
                directory.rmdir()
        if not any(pending.iterdir()):
            pending.rmdir()

    def _epic_ticket_digest(self, epic: EpicSpec) -> tuple[str, list[Path]]:
        """Tickets with their final resolution summaries, and the union of
        changed files across the epic's round reports."""
        summaries = {e.ticket: e.summary for e in read_progress(self.folder)}
        lines: list[str] = []
        changed: dict[str, None] = {}
        for ticket_id in epic.ticket_ids:
            lines.append(f"- {ticket_id}: {summaries.get(ticket_id, '(no summary recorded)')}")
            for record in read_rounds(self.folder, ticket_id):
                for path in record.report.changed_files if record.report else []:
                    changed[path] = None
        return "\n".join(lines) or "(no tickets)", [Path(p) for p in changed]

    def _close_objective(self, epic: EpicSpec) -> ObjectiveResult:
        e2e = self.folder.tests_e2e_dir(epic.id)
        if not self.require_tests_green:
            return ObjectiveResult(
                tests_passed=True,
                lint_passed=True,
                format_passed=True,
                types_passed=True,
                output="(automated checks skipped: review.require_tests_green=false)",
            )
        return run_epic_gate_checks(
            self.sandbox,
            self._rel(e2e) if self.epics_acceptance_tests and e2e.is_dir() else None,
            self._checks,
        )

    def _close_check(
        self,
        epic: EpicSpec,
        round_number: int,
        prior: ReviewFindings | None,
        report_md: str,
        decision: str | None = None,
    ) -> GateResult:
        objective = self._close_objective(epic)
        digest, changed = self._epic_ticket_digest(epic)
        return self._review_epic(
            mode="close",
            unit_id=close_unit_id(epic.id),
            epic=epic,
            unit_context=f"Tickets of this epic and their final summaries:\n{digest}",
            changed_paths=changed,
            objective=objective,
            round_number=round_number,
            prior=prior,
            report_md=report_md,
            decision=decision,
        )

    def _close_unit(
        self, epic: EpicSpec, human_resolution: str | None, initial: GateResult | None
    ) -> DialogueUnit:
        unit_id = close_unit_id(epic.id)
        initial_ledger = initial.findings if initial is not None else None
        first_prompt = render_prompt(
            "epic_close",
            self.prompt_version,
            {
                "epic_id": epic.id,
                "epic_text": epic.text,
                "e2e_dir": self._rel(self.folder.tests_e2e_dir(epic.id)),
                "failing_output": (
                    initial.objective.output if initial is not None else "(see the ledger)"
                ),
                "ledger": render_ledger(initial_ledger),
                "frozen_concept_path": str(self._frozen_version_dir / "concept.md"),
                "frozen_guidelines_path": str(self._frozen_version_dir / "guidelines.md"),
            },
            template_dir=self.template_dir,
        )
        return DialogueUnit(
            unit_id=unit_id,
            ticket_text=epic.text,
            first_prompt=self._with_human_resolution(first_prompt, human_resolution),
            round_prompt=lambda ctx: self._render_round(unit_id, epic.text, ctx, epic.id),
            review=lambda n, prior, report_md, _changed, decision: self._close_check(
                epic, n, prior, report_md, decision
            ),
            checks_pass=lambda: self._close_objective(epic).all_passed,
            escalation_kind="epic_gate",
            initial_ledger=initial_ledger,
        )

    def _run_epic_gate(self, adapter: CodingAgentAdapter, epic: EpicSpec) -> DialogueOutcome:
        """The epic gate (concept section 10.7): activate the pending tests,
        run e2e + full suite + linters, have the RA review the epic as a
        whole; on failure run the review dialogue on `E0N::close`."""
        self._activate_acceptance_tests(epic)
        unit_id = close_unit_id(epic.id)
        escalation = latest_escalation_for(self.folder, unit_id)
        resolution = escalation.resolution if escalation is not None else None
        initial: GateResult | None = None
        open_ = escalation is not None and escalation.resolution is None
        finishes = (
            escalation is not None
            and not open_
            and self._settles(escalation)
            and self._close_objective(epic).all_passed
        )
        if not read_rounds(self.folder, unit_id) and not open_ and not finishes:
            # the first check below passes a unit without a review round
            self._stop_for_unverifiable_findings(unit_id, "epic_gate", None, escalation)
            closed = self._closed_findings(escalation)
            carried = (
                escalation is not None
                and escalation.carry_findings
                and self._still_holds(unit_id, escalation)
            )
            prior = (
                ReviewFindings(
                    round=0,
                    verdict="changes_requested",
                    findings=self._decided_ledger(escalation),
                )
                if escalation is not None and (closed or carried)
                else None
            )
            initial = self._close_check(epic, 1, prior, "", resolution)
            passed = initial.passed
            if initial.findings is not None:
                ledger, passed = self._apply_closed(initial.findings, initial, closed)
                initial = replace(initial, findings=ledger, passed=passed)
            if passed:
                return DialogueOutcome(
                    None, "epic gate passed: end-to-end tests, full suite and review green", 0
                )
        return self._run_dialogue(adapter, self._close_unit(epic, resolution, initial))

    def _run_acceptance_unit(self, adapter: CodingAgentAdapter, epic: EpicSpec) -> DialogueOutcome:
        escalation = latest_escalation_for(self.folder, acceptance_unit_id(epic.id))
        resolution = escalation.resolution if escalation is not None else None
        return self._run_dialogue(adapter, self._acceptance_unit(epic, resolution))

    def _record_unit(self, unit_id: str, outcome: DialogueOutcome) -> None:
        # the unit's work is in the project: an earlier attempt's code is outdated
        clear_kept_code(self.folder, unit_id)
        record_progress(
            self.folder,
            ProgressEntry(
                timestamp=self.clock.now(),
                ticket=unit_id,
                summary=outcome.summary,
                deviations=outcome.report.deviations if outcome.report else [],
                frozen_version=self.frozen_version,
                rounds=outcome.rounds,
                basis=self._bases.get(unit_id),
            ),
        )

    def _implement_one_ticket(
        self, adapter: CodingAgentAdapter, spec: TicketSpec
    ) -> DialogueOutcome:
        escalation = latest_escalation_for(self.folder, spec.id)
        resolution = escalation.resolution if escalation is not None else None
        return self._run_dialogue(adapter, self._ticket_unit(spec, resolution))

    def _stop_for_held_back_work(self, tickets: list[str]) -> None:
        """A parallel run keeps a finished unit it could not merge (PBH-57).
        Only a parallel run merges it, so a sequential one must not implement
        it again without saying so (PBH-69)."""
        workspace = Workspace(self.folder.root)
        records = [(t, read_pending_merge(self.folder, t)) for t in tickets]
        try:
            held = [
                (ticket, branch)
                for ticket, kept in records
                if kept is not None
                and (branch := self._held_back_branch(workspace, ticket, kept)) is not None
            ]
            if not held:
                return
            renames = "; ".join(
                f"`git branch -m {branch} {workspace.held_back_name(ticket)}`"
                for ticket, branch in held
            )
        except (WorkspaceError, OSError) as exc:
            raise ProjectNotReady(
                "finished work may be held back for merging, but git cannot tell; nothing "
                f"was implemented or deleted. Repair the repository and run again: {exc}"
            ) from exc
        names = ", ".join(f"{ticket} (branch {branch})" for ticket, branch in held)
        raise ProjectNotReady(
            f"finished work is held back for merging: {names}. Only a parallel run merges it; "
            "nothing was implemented or deleted. Either switch parallel mode on again "
            "(implementation.parallel_implementation_enabled: true and max_parallel_sessions: 2 "
            "or more) and run again, or, to implement it anew instead, rename the branch: "
            f"{renames}"
        )

    def _take_over_from_parallel_run(self, tickets: list[str]) -> None:
        """A parallel run keeps the code of an escalated or interrupted unit on
        a branch or in a worktree, but its records in the project's journal. A
        sequential run must not take those for work in the project (PBH-80)."""
        self._code_elsewhere = set()
        workspace = Workspace(self.folder.root, notify=self.notify)
        try:
            self._check_escalated_code(workspace, tickets)
            # git is only asked where a parallel run has been: a project that
            # never had one must not depend on it
            ran_parallel = self.folder.journal_sessions_json.is_file()
            for ticket in tickets:
                if ran_parallel or workspace.worktrees_dir.is_dir():
                    self._set_aside_interrupted(workspace, ticket)
                self._drop_rounds_of_lost_sessions(ticket)
        except ProjectNotReady:
            raise  # also a `WorkspaceError`, but it says itself what to do
        except (WorkspaceError, OSError) as exc:
            raise ProjectNotReady(
                "a parallel run left work behind, but git cannot tell about it; nothing was "
                f"deleted. Repair the repository (worktrees are in {workspace.worktrees_dir}) "
                f"and run again: {exc}"
            ) from exc

    def _check_escalated_code(self, workspace: Workspace, tickets: list[str]) -> None:
        stops: list[str] = []
        for ticket in tickets:
            kept = read_kept_code(self.folder, ticket)
            escalation = latest_escalation_for(self.folder, ticket)
            if kept is None or escalation is None or escalation.resolution is None:
                continue  # an open escalation stops the run at the unit itself
            commit, basis = kept
            if basis != self._decision_key(ticket) or workspace.contains(commit):
                continue
            # either attempt of a failed merge may be the one merged by hand
            if any(
                workspace.contains(branch.rstrip("."))
                for branch in re.findall(r"harness/escalated-[\w.-]+", escalation.context)
            ):
                continue
            branches = workspace.branches_of(commit)
            if not branches:
                self._code_elsewhere.add(ticket)
                self.notify(
                    f"the code of {ticket} from a parallel run is not in the project and its "
                    "branch was removed or renamed; the ticket is implemented again"
                )
                continue
            branch = branches[0]
            stops.append(
                f"{ticket} (branch {branch}): merge it with `git merge {branch}` and commit, "
                "or, to implement it anew instead, rename the branch with "
                f"`git branch -m {branch} {workspace.held_back_name(ticket)}`"
            )
        if stops:
            raise ProjectNotReady(
                "the code of an escalated unit is only on a branch of the parallel run, not in "
                f"the project; nothing was implemented or deleted. {'; '.join(stops)}. You can "
                "also switch parallel mode on again "
                "(implementation.parallel_implementation_enabled: true and "
                "max_parallel_sessions: 2 or more) and run again."
            )

    def _set_aside_interrupted(self, workspace: Workspace, ticket: str) -> None:
        """A parallel run would start an interrupted unit over; so does this
        one, but its work is kept."""
        session = workspace.leftover_session(ticket)
        escalation = latest_escalation_for(self.folder, ticket)
        if session is None or (escalation is not None and escalation.resolution is None):
            return
        head = (
            workspace.commit_session(session, f"{ticket}: interrupted")
            if session.path.exists()
            else workspace.git("rev-parse", session.branch)
        )
        contained = workspace.contains(head)
        # not by the base alone: an expired reflog gives a later one
        worked = head != session.base_commit or not contained
        if worked and contained:
            workspace.discard_session(session)  # merged: its rounds hold
            mark_session_rounds(self.folder, ticket, False)
            return
        # first: a kill from here on must not leave rounds without their marker
        archive_rounds(self.folder, ticket)
        if not worked:
            workspace.discard_session(session)
            return
        write_kept_code(self.folder, ticket, head, self._decision_key(ticket))
        name = workspace.set_aside_session(session)
        self._code_elsewhere.add(ticket)
        self.notify(
            f"{ticket} was interrupted in a parallel run and is implemented again; its "
            f"unmerged work is kept on {name}"
        )

    def _drop_rounds_of_lost_sessions(self, ticket: str) -> None:
        """Rounds made in a parallel session whose branch is gone or renamed,
        e.g. after a kill: the next round must start from the project."""
        escalation = latest_escalation_for(self.folder, ticket)
        if (
            not rounds_from_session(self.folder, ticket)
            or not read_rounds(self.folder, ticket)
            or (escalation is not None and escalation.resolution is None)
        ):
            return
        archive_rounds(self.folder, ticket)
        mark_session_rounds(self.folder, ticket, False)
        self.notify(
            f"{ticket} was reviewed in a parallel run but not merged; it is implemented again "
            "(the harness/* branches keep the earlier work)"
        )

    def _held_back_branch(
        self, workspace: Workspace, ticket: str, kept: PendingMerge
    ) -> str | None:
        """The branch a run has to stop for, or `None` if `ticket` is to be
        implemented again."""
        branch = f"{PENDING_BRANCH_PREFIX}{unit_slug(ticket)}"
        if not workspace.has_branch(branch):
            self.notify(
                f"the branch {branch} with held-back work of {ticket} was removed or renamed; "
                "the ticket is implemented again"
            )
        elif kept.basis == self._decision_key(ticket) and workspace.contains(kept.commit):
            workspace.drop_pending(ticket)
            clear_pending_merge(self.folder, ticket)
            clear_kept_code(self.folder, ticket)
            mark_session_rounds(self.folder, ticket, False)
            self.notify(f"the held-back work of {ticket} is in the project: it was merged by hand")
            return None
        elif kept.basis != self._decision_key(ticket):
            name = workspace.set_aside_pending(ticket)
            self.notify(
                f"the finished work of {ticket} was made before the ticket changed; it is "
                f"implemented again and the earlier work is kept on {name}"
            )
        else:
            return branch
        # the journalled review rounds are about code that is not in the
        # project: judged by them, the ticket would count as done without it
        archive_rounds(self.folder, ticket)
        clear_pending_merge(self.folder, ticket)
        return None

    def run(
        self, folder: ProjectFolder, adapter: CodingAgentAdapter, rendered_prompt: str
    ) -> StageResult:
        guard = declared_io_for(self, folder)
        if is_stale(folder, self.frozen_version):
            raise StageError(
                f"frozen spec version {self.frozen_version} has been superseded by a later "
                "freeze; re-run against the current frozen version (T-330)"
            )
        if not self.require_tests_green and not self.require_llm_review:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict=(
                        "implementation.review.require_tests_green and require_llm_review "
                        "are both false"
                    ),
                    resolution=(
                        "every ticket's review gate in this run passes trivially, with no "
                        "automated checks and no LLM review"
                    ),
                    reasoning=(
                        "explicit project configuration (T-400) — recorded here so the gap "
                        "is visible in the audit trail rather than silent"
                    ),
                ),
            )
        if self.parallel_active:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict="implementation.parallel_implementation_enabled is true",
                    resolution=(
                        f"independent tickets are implemented concurrently, up to "
                        f"{self.max_parallel_sessions} sessions, each in its own git worktree; "
                        "finished units are merged into an integration branch one at a time"
                    ),
                    reasoning=(
                        "explicit project configuration (PBH-4) — recorded because parallel "
                        "sessions spend budget faster and can cause merge conflicts"
                    ),
                ),
            )
        frozen = read_frozen(folder, self.frozen_version)
        self._checks = frozen.checks
        requirements_text = guard.read_text(folder.requirements_md) or ""

        ticket_paths = sorted(
            p for p in folder.spec_tickets_dir.glob("*.md") if p.name != "000-overview.md"
        )
        specs = {
            spec.id: spec
            for spec in (parse_ticket_file(p, guard.read_text(p) or "") for p in ticket_paths)
        }
        epic_specs = [
            parse_epic_file(p, guard.read_text(p) or "")
            for p in sorted(folder.spec_tickets_epics_dir.glob("E*.md"))
        ]
        # PBH-60: an epic whose tickets all belong to later phases is not
        # started, and a split one says which part is still to come
        deferred = deferred_tickets(folder)
        grouped_order = [
            group for group in plan_build_order(list(specs.values()), epic_specs) if group[1]
        ]
        active = {epic_id for epic_id, _ticket_ids in grouped_order}
        waiting = {r for e in epic_specs if e.id not in active for r in e.requirement_ids}
        waiting -= {r for e in epic_specs if e.id in active for r in e.requirement_ids}
        later_requirements = waiting if deferred else set[str]()
        unmarked = {epic.id: epic.text for epic in epic_specs}
        epic_specs = [
            replace(epic, text=epic.text + epic_note(deferred, epic.id))
            for epic in epic_specs
            if epic.id in active
        ]
        units = expand_units(grouped_order, acceptance_tests=self.epics_acceptance_tests)
        if not self.epics_acceptance_tests:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict="implementation.epics.acceptance_tests is false",
                    resolution=(
                        "no epic acceptance-test units are run; each epic gate runs the full "
                        "suite and the epic close review only"
                    ),
                    reasoning=(
                        "explicit project configuration (T-670) — recorded so the missing "
                        "end-to-end verification is visible in the audit trail"
                    ),
                ),
            )

        state = resume_state(
            folder, all_units=[*units, FINAL_ACCEPTANCE_MARKER], frozen_version=self.frozen_version
        )
        epics_by_id = {epic.id: epic for epic in epic_specs}
        self._bases, plain = unit_bases(specs, epic_specs, unmarked)
        outdated = outdated_units(folder, self._bases, plain)
        self._rebuilt = built_units(folder) | outdated
        for epic in epic_specs:
            if acceptance_unit_id(epic.id) in outdated:
                stamp = self.clock.now().strftime("%Y%m%dT%H%M%SZ")
                set_aside_tests(folder, epic.id, folder.spec_invalidated_dir / f"edited-{stamp}")
        completed = set(state.completed) - outdated
        ask_old_answers_again(folder, self.clock.now(), done=completed, basis=self._decision_key)

        blocking_questions: list[str] = []
        if self.parallel_active:
            from harness.stages.parallel import run_epics_parallel

            blocking_questions = run_epics_parallel(
                self, adapter, specs, epics_by_id, grouped_order, completed
            )
        else:
            open_tickets = [
                t for _epic, tickets in grouped_order for t in tickets if t not in completed
            ]
            self._stop_for_held_back_work(open_tickets)
            self._take_over_from_parallel_run(open_tickets)
            for epic_id, ticket_ids in grouped_order:
                epic = epics_by_id[epic_id]
                if self.epics_acceptance_tests and acceptance_unit_id(epic_id) not in completed:
                    self._record_unit(
                        acceptance_unit_id(epic_id), self._run_acceptance_unit(adapter, epic)
                    )
                for ticket_id in ticket_ids:
                    if ticket_id in completed:
                        continue
                    self._record_unit(
                        ticket_id, self._implement_one_ticket(adapter, specs[ticket_id])
                    )
                if close_unit_id(epic_id) not in completed:
                    self._record_unit(close_unit_id(epic_id), self._run_epic_gate(adapter, epic))
        if blocking_questions:
            # parallel mode: independent work finished, but escalated units
            # block their dependents — no final pass over an incomplete tree
            return StageResult(
                outputs_written=[folder.journal_progress_md, folder.journal_progress_json],
                blocking_questions=blocking_questions,
            )
        drift = latest_drift(folder)
        if is_open(drift) and drift is not None and drift.proposals:
            # PBH-44: shown on every run until the user has answered
            blocking_questions = [self._drift_question(drift.context)]
        elif FINAL_ACCEPTANCE_MARKER not in completed or self._drift_unsettled(drift):
            blocking_questions = self._final_acceptance(
                requirements_text, frozen, epic_specs, drift, deferred, later_requirements
            )

        return StageResult(
            outputs_written=[
                folder.journal_progress_md,
                folder.journal_progress_json,
            ],
            blocking_questions=blocking_questions,
        )
