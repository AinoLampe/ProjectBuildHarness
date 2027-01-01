"""Phasing (`implementation.phasing: concept_decides`): what `phasing.yaml`
says, how the concept declares it, and what belongs to a later phase (PBH-60).
The tickets of later phases wait in `spec/tickets/deferred/<phase>/` until
`harness phase` promotes them."""

import re
from dataclasses import dataclass
from typing import cast

import yaml

from harness.contracts import is_folder_name
from harness.core.errors import StageError
from harness.core.markdown import YAML_FENCE_RE
from harness.dag import ticket_epic_id
from harness.folder import ProjectFolder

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
_NO_PHASING_PHRASES = ("no phasing", "none needed", "phasing is not")


@dataclass(frozen=True)
class Phase:
    """One entry of `phases`; `data` is the mapping as the file has it."""

    data: dict[str, object]

    @property
    def raw_id(self) -> object:
        return self.data.get("id")

    @property
    def id(self) -> str:
        return str(self.raw_id)

    @property
    def name(self) -> str:
        return str(self.data.get("name") or self.raw_id)

    @property
    def scope(self) -> object:
        return self.data.get("scope")

    @property
    def active(self) -> bool:
        return self.data.get("active") is True


@dataclass(frozen=True)
class Phasing:
    """The content of `phasing.yaml`. `data` is the whole mapping, so that
    writing it back keeps what the harness does not read. `well_formed` is
    false when the file or one of its phases is not a mapping: readers skip
    that, and nothing may be written back from it."""

    data: dict[str, object]
    well_formed: bool = True

    @property
    def declares_phases(self) -> bool:
        return bool(self.data.get("phases"))

    @property
    def phases(self) -> list[Phase]:
        raw = self.data.get("phases")
        entries = cast("list[object]", raw) if isinstance(raw, list) else []
        return [Phase(cast("dict[str, object]", p)) for p in entries if isinstance(p, dict)]

    @property
    def active(self) -> Phase | None:
        return next((p for p in self.phases if p.active), None)

    @property
    def next(self) -> Phase | None:
        """The phase after the active one; the first one while none is active."""
        phases = self.phases
        index = next((i for i, p in enumerate(phases) if p.active), -1)
        return phases[index + 1] if index + 1 < len(phases) else None

    @property
    def stop_after_active_phase(self) -> bool:
        return self.data.get("stop_after_active_phase") is True


def parse_phasing(text: str) -> Phasing:
    """Anything but a mapping declares nothing; raises `yaml.YAMLError`."""
    loaded: object = yaml.safe_load(text) or {}
    if not isinstance(loaded, dict):
        return Phasing({}, well_formed=False)
    data = cast("dict[str, object]", loaded)
    raw: object = data.get("phases") or []
    entries = cast("list[object]", raw) if isinstance(raw, list) else [raw]
    return Phasing(data, well_formed=all(isinstance(p, dict) for p in entries))


def load_phasing(folder: ProjectFolder) -> Phasing:
    return parse_phasing(folder.read_text(folder.spec_phasing_yaml, required=False) or "")


def write_phasing(folder: ProjectFolder, phasing: Phasing) -> None:
    folder.write_text(folder.spec_phasing_yaml, yaml.safe_dump(phasing.data, sort_keys=False))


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
        phasing = parse_phasing(yaml_text)
    except yaml.YAMLError:
        return False
    return any("active" in phase.data for phase in phasing.phases)


def _phasing_section(concept_md: str) -> str | None:
    """The text of the concept's Phasing section, the one with a YAML block
    if there are several. Without such a section, a phase list under some other
    heading, so that declared phases are not dropped unnoticed; else `None`."""
    sections = [match.group(1) for match in _PHASING_SECTION_RE.finditer(concept_md)]
    with_block = [section for section in sections if YAML_FENCE_RE.search(section)]
    if with_block or sections:
        return (with_block or sections)[0]
    elsewhere = YAML_FENCE_RE.finditer(concept_md)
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

    fence_match = YAML_FENCE_RE.search(section)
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
    if section is not None and (YAML_FENCE_RE.search(section) or _says_no_phasing(section)):
        return None
    return _PHASING_NOTICE


def check_phasing(folder: ProjectFolder, concept: str, policy: str) -> str | None:
    """The `phasing.yaml` content that `concept` asks for, checked before the
    concept is written; `None` when it says nothing and nothing is phased."""
    section = _phasing_section(concept)
    silent = section is None or not (YAML_FENCE_RE.search(section) or _says_no_phasing(section))
    if silent:
        current = folder.read_text(folder.spec_phasing_yaml, required=False) or ""
        if parse_phasing(current).declares_phases:
            lost = "'## Phasing' section" if section is None else "phasing.yaml block"
            raise StageError(f"the concept has lost its {lost} (concept §6.3)")
    if section is None:
        return None
    try:
        derived = extract_phasing_yaml(concept)
    except yaml.YAMLError as exc:
        raise StageError(f"the Phasing section is not valid YAML: {exc}") from exc
    if policy == "single" and parse_phasing(derived).declares_phases:
        raise StageError("the concept declares phases although implementation.phasing is 'single'")
    return derived


def sync_phasing(folder: ProjectFolder, policy: str) -> None:
    """Keep `phasing.yaml` in line with a newly approved concept (PBH-47).
    The phase activated with `harness phase` stays active."""
    concept = folder.read_text(folder.spec_concept_md, required=False) or ""
    derived = check_phasing(folder, concept, policy)
    if derived is None:
        return
    new = parse_phasing(derived)
    old = load_phasing(folder)
    if not (new.well_formed and old.well_formed):
        raise StageError("phasing.yaml has an entry that is not a phase; correct it by hand")
    active = old.active.raw_id if old.active else None
    if any(phase.raw_id == active for phase in new.phases):
        for phase in new.phases:
            phase.data["active"] = phase.raw_id == active
    if new != old:
        write_phasing(folder, new)


@dataclass(frozen=True)
class DeferredTicket:
    name: str
    phase: str
    epic: str


def deferred_tickets(folder: ProjectFolder) -> list[DeferredTicket]:
    tickets: list[DeferredTicket] = []
    for path in sorted(folder.spec_tickets_deferred_dir.glob("*/*.md")):
        epic = ticket_epic_id(folder.read_text(path) or "") or ""
        tickets.append(DeferredTicket(path.stem, path.parent.name, epic))
    return tickets


def later_phase_waits(folder: ProjectFolder) -> bool:
    """Whether a phase after the active one still has tickets to build."""
    phases = load_phasing(folder).phases
    active = next((i for i, p in enumerate(phases) if p.active), None)
    if active is None:
        return False
    later = {p.id for p in phases[active + 1 :]}
    return any(t.phase in later for t in deferred_tickets(folder))


def next_phase(folder: ProjectFolder) -> dict[str, str] | None:
    """The phase `harness phase --next` would activate, if it has work."""
    if not later_phase_waits(folder):
        return None
    found = load_phasing(folder).next
    return {"id": found.id, "name": found.name} if found else None


def left_over_warning(folder: ProjectFolder) -> str | None:
    """For a build that finishes although tickets are still deferred."""
    tickets = deferred_tickets(folder)
    if not tickets:
        return None
    declared = {p.id for p in load_phasing(folder).phases}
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
