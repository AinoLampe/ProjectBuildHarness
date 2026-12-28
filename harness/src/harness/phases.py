"""What belongs to a later phase (`implementation.phasing: concept_decides`,
PBH-60). The tickets of later phases wait in `spec/tickets/deferred/<phase>/`
until `harness phase` promotes them."""

import re
from dataclasses import dataclass
from typing import cast

import yaml

from harness.folder import ProjectFolder

_EPIC = re.compile(r"^### Epic\s*\n\s*(E\d{2})", re.MULTILINE)


@dataclass(frozen=True)
class DeferredTicket:
    name: str
    phase: str
    epic: str


def deferred_tickets(folder: ProjectFolder) -> list[DeferredTicket]:
    tickets: list[DeferredTicket] = []
    for path in sorted(folder.spec_tickets_deferred_dir.glob("*/*.md")):
        match = _EPIC.search(folder.read_text(path) or "")
        tickets.append(DeferredTicket(path.stem, path.parent.name, match.group(1) if match else ""))
    return tickets


def _phases(folder: ProjectFolder) -> list[dict[str, object]]:
    text = folder.read_text(folder.spec_phasing_yaml, required=False)
    loaded: object = yaml.safe_load(text or "") or {}
    if not isinstance(loaded, dict):
        return []
    raw = cast("dict[str, object]", loaded).get("phases")
    phases = cast("list[object]", raw) if isinstance(raw, list) else []
    return [cast("dict[str, object]", p) for p in phases if isinstance(p, dict)]


def later_phase_waits(folder: ProjectFolder) -> bool:
    """Whether a phase after the active one still has tickets to build."""
    phases = _phases(folder)
    active = next((i for i, p in enumerate(phases) if p.get("active") is True), None)
    if active is None:
        return False
    later = {str(p.get("id")) for p in phases[active + 1 :]}
    return any(t.phase in later for t in deferred_tickets(folder))


def next_phase(folder: ProjectFolder) -> dict[str, str] | None:
    """The phase `harness phase --next` would activate, if it has work."""
    if not later_phase_waits(folder):
        return None
    phases = _phases(folder)
    active = next(i for i, p in enumerate(phases) if p.get("active") is True)
    if active + 1 >= len(phases):
        return None
    found = phases[active + 1]
    return {"id": str(found.get("id")), "name": str(found.get("name") or found.get("id"))}


def left_over_warning(folder: ProjectFolder) -> str | None:
    """For a build that finishes although tickets are still deferred."""
    tickets = deferred_tickets(folder)
    if not tickets:
        return None
    declared = {str(p.get("id")) for p in _phases(folder)}
    listing = ", ".join(f"{t.name} (phase {t.phase})" for t in tickets)
    if all(t.phase in declared for t in tickets):
        advice = "Activate the phase with `harness phase --activate <id>`."
    else:
        advice = (
            "A phase that phasing.yaml does not declare cannot be activated: add it there, "
            "or move the ticket into spec/tickets/."
        )
    return f"some tickets are not implemented: {listing}. {advice}"


def epic_note(tickets: list[DeferredTicket], epic_id: str) -> str:
    """Appended to the text of an epic that is split over phases."""
    waiting = [t.name for t in tickets if t.epic == epic_id]
    if not waiting:
        return ""
    listing = "\n".join(f"- {name}" for name in waiting)
    return (
        "\n\n## Not part of the current phase\n"
        "These tickets of the epic belong to a later phase and are not built yet. Do not test "
        f"for or judge what they deliver:\n{listing}\n"
    )


def final_check_note(tickets: list[DeferredTicket]) -> str:
    if not tickets:
        return ""
    listing = "\n".join(f"- {t.name} (phase {t.phase}, epic {t.epic})" for t in tickets)
    return (
        "\n\n## Not part of the current phase\n"
        "Judge only what the phases so far have to deliver. These tickets belong to later "
        f"phases; do not report what they deliver as missing:\n{listing}"
    )
