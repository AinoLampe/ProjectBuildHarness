"""Differences the final check finds against the requirements (PBH-44). They
stay open until the user answers: additional tickets for what is missing, or
the difference is accepted."""

import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from harness.adapters.text import TextStageAdapter
from harness.contracts import (
    Epic,
    Finding,
    Proposal,
    TicketItem,
    TicketSet,
    parse_structured,
)
from harness.core.clock import Clock
from harness.core.errors import DagReferenceError, StageError
from harness.dag import TicketNode, topological_order
from harness.folder import ProjectFolder
from harness.freeze import read_frozen
from harness.journal import EscalationRecord, current_escalations, record_escalation
from harness.prompts import render_prompt
from harness.stages.tickets import render_epic_md, render_ticket_md, validate_epic_tickets

DRIFT = "drift"
# run-level record saying that the confirmed tickets have been written
TICKETS_ADDED = "drift_tickets_added"
ADD_TICKETS = "add_tickets"
_REQUIREMENT_ID = re.compile(r"R-\d+")


def latest_drift(folder: ProjectFolder) -> EscalationRecord | None:
    """The newest record about differences of the current build."""
    records = [
        r
        for r in current_escalations(folder)
        if r.ticket is None and r.kind in (DRIFT, TICKETS_ADDED)
    ]
    return records[-1] if records else None


def is_open(record: EscalationRecord | None) -> bool:
    return record is not None and record.resolution is None


def drift_proposals(findings: list[Finding]) -> list[Proposal]:
    ids = [f.id for f in findings]
    proposals = [
        Proposal(
            id=1,
            title="Create additional tickets",
            description=(
                "The next run writes tickets for the missing requirements, implements and "
                "reviews them, and repeats the final check. Finished tickets stay finished."
            ),
            action=ADD_TICKETS,
            finding_ids=ids,
            recommended=True,
        ),
        Proposal(
            id=2,
            title="Accept the differences",
            description=(
                "The next run repeats the final check and does not report these again. To "
                "accept only some of them, say which with `--answer` instead."
            ),
            action="waive",
            finding_ids=ids,
        ),
    ]
    # without a named difference there is nothing to write tickets for
    return proposals if findings else proposals[1:]


def _same(accepted: Finding, found: Finding) -> bool:
    if _REQUIREMENT_ID.fullmatch(accepted.location):
        return found.location == accepted.location
    return found.description == accepted.description


def without_accepted(findings: list[Finding], accepted: list[Finding]) -> list[Finding]:
    """`findings` with those the user accepted marked as settled."""
    return [
        f.model_copy(update={"status": "declined_accepted", "note": "accepted by the user"})
        if any(_same(a, f) for a in accepted)
        else f
        for f in findings
    ]


def decision_section(record: EscalationRecord | None) -> str:
    """What the final check is told about earlier answers."""
    if record is None:
        return ""
    parts: list[str] = []
    if record.closed:
        accepted = "\n".join(f"- {f.location}: {f.description}" for f in record.closed)
        parts.append(f"Accepted differences (do not report them again):\n{accepted}")
    if record.answers:
        answers = "\n".join(f"- {answer}" for answer in record.answers)
        parts.append(
            f"The user answered earlier reports:\n{answers}\n"
            "Do not report a difference these answers accept."
        )
    if not parts:
        return ""
    return "\n\n## Decisions of the user (binding)\n" + "\n\n".join(parts)


def _check_order(tickets: list[TicketItem], existing: set[str]) -> None:
    """Known references and no cycle, checked before anything is written."""
    new = {t.id for t in tickets}
    for ticket in tickets:
        for ref in (*ticket.connections.depends_on, *ticket.connections.blocks):
            if ref not in new | existing:
                raise DagReferenceError(
                    f"ticket {ticket.id!r} references unknown ticket id {ref!r}"
                )
    topological_order(
        [
            TicketNode(
                id=t.id,
                depends_on=[d for d in t.connections.depends_on if d in new],
                blocks=[b for b in t.connections.blocks if b in new],
            )
            for t in tickets
        ]
    )


@dataclass
class GapTickets:
    """Writes one additional epic with tickets for confirmed differences."""

    folder: ProjectFolder
    frozen_version: str
    clock: Clock
    adapter: TextStageAdapter
    prompt_version: str
    template_dir: Path | None = None

    def _existing(self, pattern: str) -> list[str]:
        return [p.name for p in sorted(self.folder.spec_tickets_dir.rglob(pattern))]

    def run(self, record: EscalationRecord) -> str:
        """Write the epic and its tickets, once. Returns the epic id."""
        folder = self.folder
        marker = f"the final check of {record.timestamp.isoformat()}"
        epics_dir = folder.spec_tickets_epics_dir
        epic_id = next(
            (
                p.name[:3]
                for p in sorted(epics_dir.glob("E*.md"))
                if marker in (folder.read_text(p) or "")
            ),
            None,
        )
        if epic_id is None:
            epic_id = self._write(record, marker)
        record_escalation(
            folder,
            EscalationRecord(
                timestamp=self.clock.now(),
                kind=TICKETS_ADDED,
                ticket=None,
                context=record.context,
                resolution=f"additional tickets written as epic {epic_id}",
                closed=record.closed,
                answers=record.answers,
            ),
        )
        return epic_id

    def _write(self, record: EscalationRecord, marker: str) -> str:
        folder = self.folder
        epics = [p.name[:3] for p in folder.spec_tickets_epics_dir.glob("E*.md")]
        epic_id = f"E{max((int(e[1:]) for e in epics), default=0) + 1:02d}"
        self._discard_leftovers(epic_id)
        missing = [f for f in record.ledger if f.is_unresolved]
        if not missing:
            raise StageError("there is no open difference to write tickets for")
        epic = Epic(
            id=epic_id,
            slug="missing-requirements",
            goal=f"Close the differences found by {marker}.",
            capability="; ".join(f.description for f in missing),
            acceptance_scenarios=[f"{f.location}: {f.description}" for f in missing],
            depends_on_epics=sorted(set(epics)),
            definition_of_done="Every listed difference is closed.",
            requirement_ids=[f.location for f in missing if _REQUIREMENT_ID.fullmatch(f.location)],
        )
        frozen = read_frozen(folder, self.frozen_version)
        overview = folder.read_text(folder.spec_tickets_dir / "000-overview.md") or ""
        state = (
            folder.read_text(
                folder.spec_lock_dir / self.frozen_version / "project-state.md", required=False
            )
            or ""
        )
        numbers = [int(name[:3]) for name in self._existing("[0-9][0-9][0-9]-*.md")]
        next_number = f"{(max(numbers, default=0) // 10 + 1) * 10:03d}"
        epic_file = render_epic_md(epic)
        prompt = render_prompt(
            "epic_tickets",
            self.prompt_version,
            {
                "concept": frozen.concept_text,
                "guidelines": frozen.guidelines_text,
                "project_state": state,
                "overview": overview,
                "epic_id": epic.id,
                "epic_file": epic_file,
                "earlier_tickets": "\n".join(
                    f"- {name}" for name in self._existing("[0-9][0-9][0-9]-*.md")
                ),
                "next_ticket_number": next_number,
            },
            template_dir=self.template_dir,
        )
        files = {"concept.md": frozen.concept_text, f"{epic.id}.md": epic_file}

        def call(text: str) -> str:
            return self.adapter.generate(
                text, files, template_name="epic_tickets", template_version=self.prompt_version
            ).text

        tickets = parse_structured(call(prompt), TicketSet, re_ask=call, task=prompt).tickets
        existing = {f"{n:03d}" for n in numbers}
        validate_epic_tickets(epic, tickets, set(existing))
        _check_order(tickets, existing)
        written: list[tuple[Path, str]] = []
        for ticket in tickets:
            path = folder.spec_tickets_dir / f"{ticket.id}-{ticket.slug}.md"
            if not path.resolve().is_relative_to(folder.spec_tickets_dir.resolve()):
                raise StageError(f"refusing to write ticket file outside the tickets: {path}")
            folder.write_text(path, render_ticket_md(ticket))
            written.append((path, path.name))
        epic_path = folder.spec_epic_md(epic.id, epic.slug)
        folder.write_text(epic_path, render_epic_md(epic, [t.id for t in tickets]))
        with zipfile.ZipFile(folder.root / "tickets.zip", "a") as archive:
            for path, name in [*written, (epic_path, f"epics/{epic_path.name}")]:
                archive.write(path, arcname=name)
        return epic_id

    def _discard_leftovers(self, epic_id: str) -> None:
        """Tickets of an interrupted attempt have no epic file yet."""
        aside = self.folder.spec_invalidated_dir / "interrupted-tickets"
        for path in sorted(self.folder.spec_tickets_dir.glob("[0-9]*.md")):
            if re.search(rf"### Epic\s+{epic_id}\b", self.folder.read_text(path) or ""):
                aside.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(aside / path.name))
