"""Stage 2 — epics and implementation tickets (concept v1.1 section 9): from
the frozen spec, one `epic_plan` call produces the epic plan (overview prose
plus at least one epic), then one `epic_tickets` call per epic, in epic order,
produces that epic's tickets. Both are validated contracts; the harness
renders the files, so the mandatory `### Epic`, `### Tests` and
`### Connections` sections cannot be forgotten by the model (T-640).
"""

import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness.adapters.text import TextStageAdapter
from harness.contracts import Epic, EpicPlan, TicketItem, TicketSet
from harness.core.clock import Clock
from harness.core.errors import EpicClosureError, StageError
from harness.dag import TicketNode, check_references, edges_within, topological_order
from harness.folder import ProjectFolder
from harness.freeze import FrozenSpecContent, is_stale, read_frozen
from harness.journal import DecisionRecord, record_decision
from harness.phases import parse_phasing
from harness.prompts import DEFAULT_TEMPLATE_VERSION
from harness.stages.base import StageResult, declared_io_for
from harness.stages.requirements import parse_requirement_lines
from harness.stages.text_call import TextCall, with_rejection_feedback

_NOT_PRODUCED = " — no such ticket was produced by this stage"


def _nodes(tickets: list[TicketItem]) -> list[TicketNode]:
    return [
        TicketNode(
            id=t.id,
            depends_on=list(t.connections.depends_on),
            blocks=list(t.connections.blocks),
        )
        for t in tickets
    ]


def _epic_order(plan: EpicPlan) -> list[str]:
    """Topological order of the epic DAG; `DagReferenceError` for an unknown
    epic dependency, `DagCycleError` for a cycle."""
    return topological_order(
        [TicketNode(id=e.id, depends_on=list(e.depends_on_epics)) for e in plan.epics]
    )


def validate_epic_plan(plan: EpicPlan) -> list[str]:
    """The epic ids in build order (pure; raises on a bad epic graph)."""
    return _epic_order(plan)


def uncovered_must_requirements(plan: EpicPlan, requirements_md: str) -> list[str]:
    """Ids of `must` requirements (read from the frozen normalised file)
    that no epic lists in `requirement_ids` (T-680). Empty when the spec was
    frozen without normalised requirements."""
    covered = {rid for epic in plan.epics for rid in epic.requirement_ids}
    return [
        line.id
        for line in parse_requirement_lines(requirements_md)
        if line.priority == "must" and line.id not in covered
    ]


def validate_epic_tickets(epic: Epic, tickets: list[TicketItem], taken_ids: set[str]) -> None:
    """One epic's batch: at least one ticket, all naming this epic, ids
    unique across the whole plan."""
    if not tickets:
        raise StageError(f"epic {epic.id} was given no tickets; every epic needs at least one")
    for ticket in tickets:
        if ticket.epic != epic.id:
            raise StageError(
                f"ticket {ticket.id} names epic {ticket.epic!r} but was written for epic "
                f"{epic.id!r} — every ticket belongs to exactly one known epic"
            )
        if ticket.id in taken_ids:
            raise StageError(f"duplicate ticket id {ticket.id!r} (in epic {epic.id})")
        taken_ids.add(ticket.id)


def check_epic_closure(plan: EpicPlan, tickets: list[TicketItem]) -> None:
    """A ticket may depend on a ticket of another epic only if its epic
    declares a dependency on that epic. Unknown references raise
    `DagReferenceError` first."""
    by_id = {t.id: t for t in tickets}
    epics = {e.id: e for e in plan.epics}
    check_references(_nodes(tickets), set(by_id), _NOT_PRODUCED)
    for ticket in tickets:
        for ref in ticket.connections.depends_on:
            other = by_id[ref]
            if other.epic != ticket.epic and other.epic not in epics[ticket.epic].depends_on_epics:
                raise EpicClosureError(
                    f"ticket {ticket.id} (epic {ticket.epic}) depends on ticket {other.id} "
                    f"(epic {other.epic}), but epic {ticket.epic} does not declare a "
                    f"dependency on epic {other.epic}"
                )
        for ref in ticket.connections.blocks:
            other = by_id[ref]
            if ticket.epic != other.epic and ticket.epic not in epics[other.epic].depends_on_epics:
                raise EpicClosureError(
                    f"ticket {ticket.id} (epic {ticket.epic}) blocks ticket {other.id} "
                    f"(epic {other.epic}), but epic {other.epic} does not declare a "
                    f"dependency on epic {ticket.epic}"
                )


def _dropped_cross_phase_edges(scoped: list[TicketItem], scoped_ids: set[str]) -> list[str]:
    """Connections referencing a ticket outside `scoped_ids` (a deferred
    phase) — dropped from ordering, not fatal (T-360)."""
    dropped: list[str] = []
    for t in scoped:
        for ref in (*t.connections.depends_on, *t.connections.blocks):
            if ref not in scoped_ids:
                dropped.append(f"{t.id} -> {ref}")
    return dropped


def validate_build_order(
    all_tickets: list[TicketItem], scoped_tickets: list[TicketItem]
) -> tuple[list[str], list[str]]:
    """Validate every Connections reference across `all_tickets`
    (`DagReferenceError` for a dangling id), then produce the topological
    build order for `scoped_tickets` only. A reference satisfied by a
    ticket outside the scoped set (a deferred phase) is a legitimate cross-
    phase dependency: dropped from ordering and returned as `dropped_edges`
    for the caller to journal. Returns `(build_order, dropped_edges)`."""
    check_references(_nodes(all_tickets), {t.id for t in all_tickets}, _NOT_PRODUCED)
    scoped_ids = {t.id for t in scoped_tickets}
    dropped_edges = _dropped_cross_phase_edges(scoped_tickets, scoped_ids)
    nodes = edges_within(_nodes(scoped_tickets), scoped_ids)
    return topological_order(nodes), dropped_edges


def filter_active_phase(tickets: list[TicketItem], active_phase: str | None) -> list[TicketItem]:
    """Keep tickets whose declared phase matches `active_phase` (or that
    have no phase tag at all). Other phases are deferred."""
    if active_phase is None:
        return list(tickets)
    return [t for t in tickets if t.phase is None or t.phase == active_phase]


def _one_line_goal(body: str) -> str:
    lines = [ln.strip() for ln in body.splitlines()]
    content = [ln for ln in lines if ln and not ln.startswith("#")]
    return content[0] if content else "(no goal given)"


def _ids_text(ids: list[str]) -> str:
    return ", ".join(ids)


def next_ticket_number(taken: Iterable[int]) -> str:
    """The first number of the next free block of ten."""
    return f"{(max(taken, default=0) // 10 + 1) * 10:03d}"


def ticket_file(directory: Path, item: TicketItem) -> tuple[Path, str]:
    return directory / f"{item.id}-{item.slug}.md", render_ticket_md(item)


def check_inside(path: Path, root: Path, named: str) -> None:
    """Refuse a file name that leads out of `root`, which `named` describes."""
    if not path.resolve().is_relative_to(root.resolve()):
        raise StageError(f"refusing to write ticket file outside {named}: {path}")


def add_to_tickets_zip(
    folder: ProjectFolder, mode: Literal["w", "a"], files: list[Path], epics: list[Path]
) -> None:
    with zipfile.ZipFile(folder.tickets_zip, mode) as archive:
        for path in files:
            archive.write(path, arcname=path.name)
        for path in epics:
            archive.write(path, arcname=f"epics/{path.name}")


def render_ticket_md(item: TicketItem) -> str:
    """The ticket file: the model's prose, then the harness-rendered
    mandatory `### Epic`, optional `### Phase`, `### Tests` and
    `### Connections` sections (parsed back by `parse_ticket_file`)."""
    parts = [item.body.rstrip(), f"### Epic\n{item.epic}"]
    if item.phase:
        parts.append(f"### Phase\n{item.phase}")
    parts.append("### Tests\n" + "\n".join(f"- {path}" for path in item.tests))
    conn = item.connections
    parts.append(
        "### Connections\n"
        f"- depends on: {_ids_text(conn.depends_on)}\n"
        f"- blocks: {_ids_text(conn.blocks)}\n"
        f"- relates to: {_ids_text(conn.relates_to)}"
    )
    return "\n\n".join(parts) + "\n"


def render_epic_md(epic: Epic, ticket_ids: list[str] | None = None) -> str:
    """The epic file (`spec/tickets/epics/E0N-<slug>.md`); `ticket_ids` is
    filled in once the epic's tickets are known."""
    scenarios = "\n".join(f"- {sc}" for sc in epic.acceptance_scenarios)
    tickets = "\n".join(f"- {tid}" for tid in ticket_ids or [])
    requirements = (
        f"### Requirements\n{chr(10).join(f'- {rid}' for rid in epic.requirement_ids)}\n\n"
        if epic.requirement_ids
        else ""
    )
    return (
        f"# {epic.id} — {epic.slug}\n\n"
        f"### Epic\n{epic.id}\n\n"
        f"### Goal\n{epic.goal}\n\n"
        f"### Capability\n{epic.capability}\n\n"
        f"### Depends on epics\n- depends on epics: {_ids_text(epic.depends_on_epics)}\n\n"
        f"### Acceptance scenarios\n{scenarios}\n\n"
        f"### Definition of done\n{epic.definition_of_done}\n\n"
        f"{requirements}"
        f"### Tickets\n{tickets}\n"
    )


def render_overview_md(
    plan: EpicPlan, order: list[str], tickets_by_epic: dict[str, list[str]] | None = None
) -> str:
    """The model's overview prose plus the harness-rendered `## Epics`
    section: epic order and, once known, each epic's ticket ids."""
    by_id = {e.id: e for e in plan.epics}
    lines = ["## Epics", "", "Build order: " + " -> ".join(order), ""]
    for index, epic_id in enumerate(order, start=1):
        epic = by_id[epic_id]
        deps = _ids_text(epic.depends_on_epics) or "none"
        ids = _ids_text((tickets_by_epic or {}).get(epic_id, [])) or "(not yet written)"
        lines.append(f"{index}. {epic.id} {epic.slug} — {epic.goal}")
        lines.append(f"   - depends on epics: {deps}")
        lines.append(f"   - tickets: {ids}")
    return plan.overview_md.rstrip() + "\n\n" + "\n".join(lines) + "\n"


_MAX_FILE_NAME_BYTES = 200


@dataclass
class TicketsStage:
    folder: ProjectFolder
    frozen_version: str
    clock: Clock
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    regeneration_feedback: str | None = None

    @property
    def inputs(self) -> list[Path]:
        version_dir = self.folder.spec_lock_dir / self.frozen_version
        return [
            version_dir / "concept.md",
            version_dir / "guidelines.md",
            version_dir / "project-state.md",
            self.folder.spec_phasing_yaml,
        ]

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.spec_tickets_overview_md,
            self.folder.tickets_zip,
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
        ]

    def _generate[M: EpicPlan | TicketSet](
        self,
        adapter: TextStageAdapter,
        template: str,
        variables: dict[str, str],
        files: dict[str, str],
        model_cls: type[M],
        feedback: str | None = None,
    ) -> M:
        text = TextCall(adapter, self.prompt_version, self.template_dir)
        prompt = with_rejection_feedback(text.render(template, variables), feedback)
        return text.structured(template, prompt, files, model_cls)

    def _plan_epics(
        self,
        adapter: TextStageAdapter,
        variables: dict[str, str],
        files: dict[str, str],
        requirements_text: str,
    ) -> EpicPlan:
        """The epic plan, with one bounded re-ask for `must` requirements it
        leaves uncovered, then fail loudly naming the ids (T-680)."""

        def plan_with(feedback: str | None) -> EpicPlan:
            return self._generate(adapter, "epic_plan", variables, files, EpicPlan, feedback)

        plan = plan_with(self.regeneration_feedback)
        uncovered = uncovered_must_requirements(plan, requirements_text)
        if not uncovered:
            return plan
        plan = plan_with(
            (self.regeneration_feedback + "\n\n" if self.regeneration_feedback else "")
            + "Your epic plan leaves these `must` requirements uncovered: "
            + ", ".join(uncovered)
            + ". Every `must` requirement id must appear in the `requirement_ids` of at "
            "least one epic."
        )
        still = uncovered_must_requirements(plan, requirements_text)
        if still:
            raise StageError(
                "the epic plan leaves `must` requirement(s) uncovered: " + ", ".join(still)
            )
        return plan

    def _generate_tickets(
        self,
        adapter: TextStageAdapter,
        plan: EpicPlan,
        epic_order: list[str],
        frozen: FrozenSpecContent,
        project_state: str,
    ) -> list[TicketItem]:
        """The tickets of every epic, one model call per epic in build order."""
        epics = {e.id: e for e in plan.epics}
        overview = render_overview_md(plan, epic_order)
        all_tickets: list[TicketItem] = []
        taken_ids: set[str] = set()
        for epic_id in epic_order:
            epic = epics[epic_id]
            earlier = (
                "\n".join(f"- {t.id} ({t.epic}): {_one_line_goal(t.body)}" for t in all_tickets)
                or "(none — this is the first epic)"
            )
            epic_file = render_epic_md(epic)
            ticket_set = self._generate(
                adapter,
                "epic_tickets",
                {
                    "concept": frozen.concept_text,
                    "guidelines": frozen.guidelines_text,
                    "project_state": project_state,
                    "overview": overview,
                    "epic_id": epic.id,
                    "epic_file": epic_file,
                    "earlier_tickets": earlier,
                    "next_ticket_number": next_ticket_number(int(i) for i in taken_ids),
                },
                {
                    "concept.md": frozen.concept_text,
                    "guidelines.md": frozen.guidelines_text,
                    "project-state.md": project_state,
                    "overview.md": overview,
                    f"{epic.id}.md": epic_file,
                },
                TicketSet,
            )
            validate_epic_tickets(epic, ticket_set.tickets, taken_ids)
            all_tickets.extend(ticket_set.tickets)
        return all_tickets

    def _write_files(
        self,
        folder: ProjectFolder,
        plan: EpicPlan,
        epic_order: list[str],
        scoped: list[TicketItem],
        deferred: list[TicketItem],
    ) -> list[Path]:
        """Write the overview, epics, tickets and `tickets.zip`; returns what
        was written."""
        epics = {e.id: e for e in plan.epics}
        tickets_by_epic = {e: [t.id for t in scoped if t.epic == e] for e in epic_order}
        # PBH-43: every file is rendered and checked before the first is written
        overview_path = folder.spec_tickets_overview_md
        overview = (overview_path, render_overview_md(plan, epic_order, tickets_by_epic))
        epic_files = [
            (
                folder.spec_epic_md(epics[e].id, epics[e].slug),
                render_epic_md(epics[e], tickets_by_epic[e]),
            )
            for e in epic_order
        ]
        ticket_files = [ticket_file(folder.spec_tickets_dir, t) for t in scoped]
        # T-540: a deferred-phase ticket is archived, not discarded, so
        # `harness phase --next` can promote it later without re-generating
        # Stage 2 output.
        deferred_files = [
            ticket_file(folder.spec_tickets_deferred_phase_dir(t.phase or "unphased"), t)
            for t in deferred
        ]
        for files, root in (
            (ticket_files, folder.spec_tickets_dir),
            (epic_files, folder.spec_tickets_epics_dir),
            (deferred_files, folder.spec_tickets_deferred_dir),
        ):
            for path, _text in files:
                check_inside(path, root, str(root))
                if len(path.name.encode("utf-8")) > _MAX_FILE_NAME_BYTES:
                    raise StageError(f"ticket file name is too long: {path.name}")

        for path, text in (overview, *epic_files, *ticket_files, *deferred_files):
            folder.write_text(path, text)
        written = [overview_path, *(path for path, _ in ticket_files)]
        epic_paths = [path for path, _ in epic_files]
        add_to_tickets_zip(folder, "w", written, epic_paths)
        return [*written, *epic_paths, *(path for path, _ in deferred_files), folder.tickets_zip]

    def run(self, folder: ProjectFolder, adapter: TextStageAdapter) -> StageResult:
        guard = declared_io_for(self, folder)
        if is_stale(folder, self.frozen_version):
            raise StageError(
                f"frozen spec version {self.frozen_version} has been superseded by a later "
                "freeze; re-run against the current frozen version (T-330)"
            )
        frozen = read_frozen(folder, self.frozen_version)
        phasing_text = guard.read_text(self.folder.spec_phasing_yaml) or ""
        project_state = (
            guard.read_text(self.folder.spec_lock_dir / self.frozen_version / "project-state.md")
            or ""
        )
        active = parse_phasing(phasing_text).active
        active_phase = active.id if active else None
        base_files = {
            "concept.md": frozen.concept_text,
            "guidelines.md": frozen.guidelines_text,
            "phasing.yaml": phasing_text,
            "project-state.md": project_state,
        }

        plan_variables = {
            "concept": frozen.concept_text,
            "guidelines": frozen.guidelines_text,
            "phasing": phasing_text,
            "project_state": project_state,
            "requirements": frozen.requirements_text or "(no normalised requirements)",
        }
        if frozen.requirements_text:
            base_files["requirements-normalised.md"] = frozen.requirements_text
        plan = self._plan_epics(adapter, plan_variables, base_files, frozen.requirements_text)
        epic_order = validate_epic_plan(plan)
        all_tickets = self._generate_tickets(adapter, plan, epic_order, frozen, project_state)

        check_epic_closure(plan, all_tickets)
        scoped_tickets = filter_active_phase(all_tickets, active_phase)
        _order, dropped_edges = validate_build_order(all_tickets, scoped_tickets)
        scoped_ids = {t.id for t in scoped_tickets}
        deferred_tickets = [t for t in all_tickets if t.id not in scoped_ids]

        outputs_written = self._write_files(
            folder, plan, epic_order, scoped_tickets, deferred_tickets
        )
        if dropped_edges:
            record_decision(
                folder,
                DecisionRecord(
                    timestamp=self.clock.now(),
                    ticket=None,
                    conflict=(
                        "active-phase tickets reference tickets outside the active phase: "
                        + ", ".join(dropped_edges)
                    ),
                    resolution=(
                        "cross-phase edges dropped from this phase's build order (satisfied by "
                        "a deferred phase, not a same-phase ordering constraint)"
                    ),
                    reasoning=(
                        "concept section 9.4: only active-phase tickets are implemented now; a "
                        "dependency on a later phase's ticket is not a cycle or an error, "
                        "just outside this phase's scope"
                    ),
                ),
            )
            outputs_written += [folder.journal_decisions_md, folder.journal_decisions_json]

        return StageResult(outputs_written=outputs_written)
