"""The tickets and epics of a project as read back from `spec/tickets/`, and
the order their units are built in (concept §10.2, T-640, T-670)."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from harness.completion import basis_of
from harness.core.errors import StageError
from harness.dag import (
    TicketNode,
    normalise_ticket_id,
    parallel_batches_grouped,
    ticket_epic_id,
    topological_order_grouped,
)
from harness.folder import ProjectFolder
from harness.journal import FINAL_ACCEPTANCE_MARKER
from harness.phases import deferred_tickets, epic_note

_CONNECTIONS_LINE_RE = re.compile(r"-\s*(depends on|blocks)\s*:\s*(.*)", re.IGNORECASE)
_FILENAME_NUMBER_RE = re.compile(r"^(\d{3})")
# exactly `### Tests`: a `#### Tests` heading of the ticket's text is not it
_TESTS_SECTION_RE = re.compile(
    r"^###[ \t]*Tests[ \t]*$(.*?)(?=^##|\Z)", re.IGNORECASE | re.DOTALL | re.MULTILINE
)
_BULLET_LINE_RE = re.compile(r"^-\s*(.+)$")
_EPIC_DEPS_RE = re.compile(r"-\s*depends on epics\s*:\s*(.*)", re.IGNORECASE)
_EPIC_ID_IN_TEXT_RE = re.compile(r"\bE\d{2}\b")
_EPIC_FILENAME_RE = re.compile(r"^(E\d{2})-")
_SECTION_RE = r"###\s*{name}\s*\n(.*?)(?=\n###\s|\Z)"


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
    epic = ticket_epic_id(text)
    if epic is None:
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
        epic=epic,
    )


def _section(text: str, name: str) -> str:
    match = re.search(_SECTION_RE.format(name=name), text, re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else ""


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


def load_tickets(
    folder: ProjectFolder, read: Callable[[Path], str | None] | None = None
) -> list[TicketSpec]:
    """Every ticket of the project, in file order; raises `StageError` for one
    that cannot be parsed. `read` is a stage's guarded reader."""
    read = read or folder.read_text
    return [parse_ticket_file(p, read(p) or "") for p in folder.ticket_files()]


def load_epics(
    folder: ProjectFolder, read: Callable[[Path], str | None] | None = None
) -> list[EpicSpec]:
    """Every epic of the project, by id; raises like `load_tickets`."""
    read = read or folder.read_text
    return [parse_epic_file(p, read(p) or "") for p in folder.epic_files()]


def load_tickets_and_epics(
    folder: ProjectFolder, read: Callable[[Path], str | None] | None = None
) -> tuple[list[TicketSpec], list[EpicSpec]]:
    return load_tickets(folder, read), load_epics(folder, read)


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


def _grouped_nodes(
    specs: list[TicketSpec], epics: list[EpicSpec]
) -> tuple[dict[str, list[TicketNode]], dict[str, list[str]]]:
    """The tickets of each epic as graph nodes, and the epics' own edges."""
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
    return groups, {epic.id: list(epic.depends_on_epics) for epic in epics}


def plan_build_order(specs: list[TicketSpec], epics: list[EpicSpec]) -> list[tuple[str, list[str]]]:
    """Epics in topological order of the epic DAG, tickets in topological
    order within each epic (T-640). A ticket naming an epic with no epic
    file is an error (`StageError`); a cyclic graph raises `DagCycleError`."""
    return topological_order_grouped(*_grouped_nodes(specs, epics))


def plan_parallel_batches(
    specs: list[TicketSpec], epics: list[EpicSpec]
) -> list[tuple[str, list[list[str]]]]:
    """Per epic (in `plan_build_order`'s epic order), the waves of tickets that
    can run concurrently (PBH-5). Same errors as `plan_build_order`."""
    return parallel_batches_grouped(*_grouped_nodes(specs, epics))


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
    tickets, epics = load_tickets_and_epics(folder)
    specs = {spec.id: spec for spec in tickets}
    active = {spec.epic for spec in specs.values()}
    deferred = deferred_tickets(folder)
    return unit_bases(
        specs,
        [replace(e, text=e.text + epic_note(deferred, e.id)) for e in epics if e.id in active],
        {e.id: e.text for e in epics},
    )
