"""Activating the next phase (T-540, concept §9.4), for `harness phase` and
the UI."""

from dataclasses import dataclass
from typing import cast

import yaml

from harness.config import HarnessConfig
from harness.core.errors import HarnessError
from harness.folder import ProjectFolder
from harness.journal import latest_gate_outcome, open_escalations, read_progress
from harness.stages.implement import parse_ticket_file


class PhaseRefused(HarnessError):
    """The phase cannot be activated now; the message says why."""


@dataclass(frozen=True)
class Activation:
    phase: str
    promoted: list[str]


def activate_phase(
    folder: ProjectFolder, config: HarnessConfig, *, phase: str | None = None
) -> Activation:
    """Activate `phase`, or the one after the active phase, and promote its
    deferred tickets into `spec/tickets/`. Refused while the active phase has
    open tickets or an escalation is open."""
    if config.implementation.phasing == "single":
        raise PhaseRefused("phasing is disabled (implementation.phasing: single)")
    phasing_text = folder.read_text(folder.spec_phasing_yaml, required=False)
    if not phasing_text:
        raise PhaseRefused("no phasing declared for this project (spec/phasing.yaml is empty)")

    loaded = cast("dict[str, object]", yaml.safe_load(phasing_text) or {})
    phases = cast("list[dict[str, object]]", loaded.get("phases") or [])
    if not phases:
        raise PhaseRefused("phasing.yaml declares no phases")

    active_phase = next((p for p in phases if p.get("active") is True), None)
    if active_phase is not None:
        ticket_paths = sorted(
            p for p in folder.spec_tickets_dir.glob("*.md") if p.name != "000-overview.md"
        )
        ticket_ids = [parse_ticket_file(p, folder.read_text(p) or "").id for p in ticket_paths]
        done_ids = {entry.ticket for entry in read_progress(folder)}
        incomplete = [tid for tid in ticket_ids if tid not in done_ids]
        if incomplete:
            raise PhaseRefused(
                f"the active phase {active_phase.get('id')!r} is not complete yet "
                f"(pending: {', '.join(incomplete)})"
            )

    blocking_escalations = open_escalations(folder)
    if blocking_escalations:
        listing = "".join(f"\n  - [{e.kind}] {e.ticket or 'run'}" for e in blocking_escalations)
        raise PhaseRefused(f"resolve open escalations before activating the next phase:{listing}")

    if phase is not None:
        target = next((p for p in phases if p.get("id") == phase), None)
    else:
        current_index = phases.index(active_phase) if active_phase is not None else -1
        target = phases[current_index + 1] if current_index + 1 < len(phases) else None

    if target is None:
        raise PhaseRefused("no phase to activate")

    # activating changes these results, which would pass for an edit by the
    # user and drop the feedback of the rejection (PBH-77)
    for stage in ("concept", "tickets"):
        outcome = latest_gate_outcome(folder, stage)
        if outcome is not None and outcome.decision == "reject" and not outcome.feedback_used:
            raise PhaseRefused(
                f"the {stage} stage was rejected and has not been generated again yet; "
                "run `harness run` first"
            )

    for candidate in phases:
        candidate["active"] = candidate is target
    loaded["phases"] = phases
    folder.write_text(folder.spec_phasing_yaml, yaml.safe_dump(loaded, sort_keys=False))

    target_id = str(target.get("id"))
    deferred_dir = folder.spec_tickets_deferred_phase_dir(target_id)
    promoted: list[str] = []
    if deferred_dir.is_dir():
        for ticket_path in sorted(deferred_dir.glob("*.md")):
            destination = folder.spec_tickets_dir / ticket_path.name
            ticket_path.rename(destination)
            folder.note_moved(ticket_path, destination)
            promoted.append(ticket_path.name)
    return Activation(phase=target_id, promoted=promoted)
