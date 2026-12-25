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


def later_phase_exists(folder: ProjectFolder) -> bool:
    """Whether `harness phase --next` has a phase left to activate."""
    text = folder.read_text(folder.spec_phasing_yaml, required=False)
    loaded: object = yaml.safe_load(text or "") or {}
    if not isinstance(loaded, dict):
        return False
    raw = cast("dict[str, object]", loaded).get("phases")
    phases = cast("list[object]", raw) if isinstance(raw, list) else []
    for index, phase in enumerate(phases):
        if isinstance(phase, dict) and cast("dict[str, object]", phase).get("active") is True:
            return index + 1 < len(phases)
    return False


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
