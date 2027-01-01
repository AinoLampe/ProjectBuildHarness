"""Builders for project folders (PBH-96)."""

from pathlib import Path

from harness.contracts import Epic, TicketItem
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.freeze import freeze_spec
from harness.stages.tickets import render_epic_md, render_ticket_md
from tests.fakes.configs import VALID_CONFIG
from tests.fakes.fake_tickets import epic_json, ticket_json
from tests.fakes.scripts import FIXED


def seed_project(tmp_path: Path) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.harness_config_yaml, VALID_CONFIG)
    return folder


def write_project(tmp_path: Path) -> tuple[ProjectFolder, str]:
    """E01 (T-010 -> T-020) and E02 (depends on E01; T-030)."""
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_guidelines_md, "# Guidelines")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    version = freeze_spec(folder, FrozenClock(FIXED)).version
    e01 = Epic.model_validate(
        epic_json("E01", "core", scenarios=["Given a core When used Then ok"])
    )
    e02 = Epic.model_validate(
        epic_json("E02", "api", ["E01"], ["Given an api When called Then ok"])
    )
    folder.write_text(folder.spec_epic_md("E01", "core"), render_epic_md(e01, ["010", "020"]))
    folder.write_text(folder.spec_epic_md("E02", "api"), render_epic_md(e02, ["030"]))
    items = [
        ticket_json("010", "a", "E01", blocks=["020"]),
        ticket_json("020", "b", "E01"),
        ticket_json("030", "c", "E02", depends_on=["020"]),
    ]
    for raw in items:
        item = TicketItem.model_validate(raw)
        folder.write_text(
            folder.spec_tickets_dir / f"{item.id}-{item.slug}.md", render_ticket_md(item)
        )
    return folder, version


def write_epic(folder: ProjectFolder, epic_id: str = "E01") -> None:
    epic = Epic.model_validate(epic_json(epic_id, "core"))
    folder.write_text(folder.spec_epic_md(epic.id, epic.slug), render_epic_md(epic))


def setup_project(tmp_path: Path) -> tuple[ProjectFolder, str]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_guidelines_md, "# Guidelines")
    frozen = freeze_spec(folder, FrozenClock(FIXED))
    folder.write_text(
        folder.spec_tickets_dir / "010-scaffolding.md",
        "# T-010\n\n### Epic\nE01\n\n## Connections\n- depends on:\n- blocks: 020\n",
    )
    folder.write_text(
        folder.spec_tickets_dir / "020-core.md",
        "# T-020\n\n### Epic\nE01\n\n## Connections\n- depends on: 010\n",
    )
    write_epic(folder)
    return folder, frozen.version


def seeded_folder(tmp_path: Path) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_project_state_md, "# Project state\n\nMode: greenfield")
    return folder


def ticket_md(number: int, depends: list[int] | None = None, epic: str = "E01") -> str:
    deps = ", ".join(f"{d:03d}" for d in depends or [])
    return (
        f"# T-{number:03d}\n\n### Epic\n{epic}\n\n## Connections\n- depends on: {deps}\n- blocks:\n"
    )


def make_project(
    tmp_path: Path, tickets: dict[int, list[int]], extra_epics: dict[str, list[str]] | None = None
) -> tuple[ProjectFolder, str]:
    root = tmp_path / "proj"
    folder = ProjectFolder(root)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_guidelines_md, "# Guidelines")
    frozen = freeze_spec(folder, FrozenClock(FIXED))
    for number, depends in tickets.items():
        folder.write_text(
            folder.spec_tickets_dir / f"{number:03d}-t.md", ticket_md(number, depends)
        )
    epic = Epic.model_validate(epic_json("E01", "core"))
    folder.write_text(folder.spec_epic_md(epic.id, epic.slug), render_epic_md(epic))
    for epic_id, deps in (extra_epics or {}).items():
        other = Epic.model_validate(epic_json(epic_id, epic_id.lower(), depends_on=deps))
        folder.write_text(folder.spec_epic_md(other.id, other.slug), render_epic_md(other))
    return folder, frozen.version
