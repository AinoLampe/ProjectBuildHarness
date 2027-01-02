"""Activating the next phase (T-540, concept §9.4), for `harness phase` and
the UI."""

from dataclasses import dataclass

from harness.build_plan import load_tickets
from harness.config import HarnessConfig
from harness.core.errors import HarnessError
from harness.folder import ProjectFolder
from harness.journal import latest_gate_outcome, open_escalations, read_progress
from harness.phases import Phasing, parse_phasing, write_phasing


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
    phasing = _declared_phasing(folder, config)
    _refuse_while_unfinished(folder, phasing)

    if phase is not None:
        target = next((p for p in phasing.phases if p.raw_id == phase), None)
    else:
        target = phasing.next

    if target is None or not phasing.well_formed:
        raise PhaseRefused("no phase to activate")

    _refuse_after_a_rejection(folder)

    for candidate in phasing.phases:
        candidate.data["active"] = candidate.data is target.data
    write_phasing(folder, phasing)

    return Activation(phase=target.id, promoted=_promote_tickets(folder, target.id))


def _declared_phasing(folder: ProjectFolder, config: HarnessConfig) -> Phasing:
    if config.implementation.phasing == "single":
        raise PhaseRefused("phasing is disabled (implementation.phasing: single)")
    phasing_text = folder.read_text(folder.spec_phasing_yaml, required=False)
    if not phasing_text:
        raise PhaseRefused("no phasing declared for this project (spec/phasing.yaml is empty)")

    phasing = parse_phasing(phasing_text)
    if not phasing.declares_phases:
        raise PhaseRefused("phasing.yaml declares no phases")
    return phasing


def _refuse_while_unfinished(folder: ProjectFolder, phasing: Phasing) -> None:
    """Refuse while the active phase has open tickets or an escalation is open."""
    active_phase = phasing.active
    if active_phase is not None:
        ticket_ids = [spec.id for spec in load_tickets(folder)]
        done_ids = {entry.ticket for entry in read_progress(folder)}
        incomplete = [tid for tid in ticket_ids if tid not in done_ids]
        if incomplete:
            raise PhaseRefused(
                f"the active phase {active_phase.raw_id!r} is not complete yet "
                f"(pending: {', '.join(incomplete)})"
            )

    blocking_escalations = open_escalations(folder)
    if blocking_escalations:
        listing = "".join(f"\n  - [{e.kind}] {e.ticket or 'run'}" for e in blocking_escalations)
        raise PhaseRefused(f"resolve open escalations before activating the next phase:{listing}")


def _refuse_after_a_rejection(folder: ProjectFolder) -> None:
    # activating changes these results, which would pass for an edit by the
    # user and drop the feedback of the rejection (PBH-77)
    for stage in ("concept", "tickets"):
        outcome = latest_gate_outcome(folder, stage)
        if outcome is not None and outcome.decision == "reject" and not outcome.feedback_used:
            raise PhaseRefused(
                f"the {stage} stage was rejected and has not been generated again yet; "
                "run `harness run` first"
            )


def _promote_tickets(folder: ProjectFolder, phase_id: str) -> list[str]:
    deferred_dir = folder.spec_tickets_deferred_phase_dir(phase_id)
    promoted: list[str] = []
    if deferred_dir.is_dir():
        for ticket_path in sorted(deferred_dir.glob("*.md")):
            destination = folder.spec_tickets_dir / ticket_path.name
            ticket_path.rename(destination)
            folder.note_moved(ticket_path, destination)
            promoted.append(ticket_path.name)
    return promoted
