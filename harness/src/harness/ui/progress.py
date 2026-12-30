"""The project's state for the run page (PBH-32), from `harness.state`."""

import re
from pathlib import Path
from typing import Any, cast

from harness import config_store
from harness.config import load_config
from harness.contracts import Proposal
from harness.core.errors import HarnessError
from harness.drift import DRIFT
from harness.folder import ProjectFolder
from harness.interview_progress import load_progress
from harness.journal import CLOSING_ACTIONS, EscalationRecord, RunLogEntry
from harness.phases import next_phase
from harness.redact import redact
from harness.stages.concept import load_round
from harness.state import ProjectState, gate_artifacts, read_state
from harness.tree import has_own_spec_folder
from harness.ui import render
from harness.workspace import INTEGRATION_BRANCH, Workspace

# the stages `--from` can rebuild, with what is moved aside
REBUILD = {
    "requirements": "the requirements, the survey and everything after them",
    "concept": "the concept, the guidelines and the tickets",
    "guidelines": "the guidelines and the tickets",
    "tickets": "the tickets",
    "implement": "the implementation results",
}


def missing_parts(project: Path) -> list[str]:
    """What has to be there before a run can start: `config`, `requirements`."""
    document = config_store.load(project / "harness.config.yaml")
    missing = [] if document.exists and not document.issues else ["config"]
    folder = ProjectFolder(project)
    try:
        requirements = folder.read_text(folder.requirements_md, required=False) or ""
    except (HarnessError, OSError, ValueError):
        requirements = ""
    if not requirements.strip():
        missing.append("requirements")
    return missing


def interview_history(project: Path) -> list[dict[str, Any]]:
    """The answered rounds of the interview, for reading them again (PBH-33)."""
    try:
        folder = ProjectFolder(project)
        saved = load_progress(folder.read_text(folder.spec_interview_json, required=False))
        if saved is None:
            return []
        rounds = [load_round(step.value) for step in saved.steps if step.kind == "answers"]
    except (HarnessError, OSError, ValueError):
        return []  # the run itself says what is wrong with the file
    return [
        {"asked": asked.model_dump(mode="json"), "answers": answers.model_dump(mode="json")}
        for asked, answers in rounds
    ]


def approved_results(project: Path) -> list[dict[str, Any]]:
    """The results approved so far, to be read again (PBH-34)."""
    folder = ProjectFolder(project)
    try:
        config = load_config(folder.harness_config_yaml)
        approvals = read_state(folder, config).approvals
        results: list[dict[str, Any]] = []
        for stage, path in gate_artifacts(folder).items():
            if approvals[stage] not in ("approve", "edit") or not path.is_file():
                continue
            results.append(
                {
                    "stage": stage,
                    "html": render.html(path.read_text(encoding="utf-8")),
                    "documents": render.tickets(project) if stage == "tickets" else [],
                }
            )
    except (HarnessError, OSError, ValueError):
        return []  # the run state says what is wrong
    return results


def run_log(project: Path) -> dict[str, Any]:
    """The entries of `harness log`, newest first (PBH-91). A line that cannot
    be read is counted and left out; the last line of a running run may not be
    written completely yet."""
    path = ProjectFolder(project).journal_run_log
    try:
        text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    except OSError as exc:
        return {"entries": [], "problem": redact(f"the run log cannot be read: {exc}")}
    lines = [line for line in text.splitlines() if line.strip()]
    entries: list[dict[str, Any]] = []
    damaged = 0
    for number, line in enumerate(lines, start=1):
        try:
            entry = RunLogEntry.model_validate_json(line)
        except ValueError:
            damaged += not (number == len(lines) and not text.endswith("\n"))
            continue
        entries.append(
            _redacted(
                {
                    "time": entry.timestamp.isoformat(),
                    "stage": entry.stage,
                    "model": entry.model,
                    "template": f"{entry.prompt_template}@{entry.prompt_version}",
                    "input_tokens": entry.input_tokens,
                    "output_tokens": entry.output_tokens,
                    "cost_usd": entry.estimated_cost_usd,
                    "session": entry.session,
                }
            )
        )
    problem = f"{damaged} line(s) of the run log are damaged and not shown" if damaged else None
    return {"entries": entries[::-1], "problem": problem}


def _branch_note(project: Path) -> str | None:
    workspace = Workspace(project)
    try:
        if not workspace.is_repo() or workspace.current_branch() != INTEGRATION_BRANCH:
            return None
    except (HarnessError, OSError):
        return None
    return (
        f"Parallel mode works on the branch {INTEGRATION_BRANCH}. Back to your branch: "
        f"`git checkout -`; to take over the result there: `git merge {INTEGRATION_BRANCH}`."
    )


def project_progress(project: Path) -> dict[str, Any]:
    folder = ProjectFolder(project)
    info: dict[str, Any] = {
        "started": folder.spec_increment_json.is_file(),
        "branch_note": _branch_note(project),
        "own_spec_folder": has_own_spec_folder(project),
        "state": None,
        "problem": None,
    }
    try:
        config = load_config(folder.harness_config_yaml)
        info["subscription"] = config.subscription_mode
        info["budget_usd"] = config.budget.max_usd_per_run
        state = read_state(folder, config)
        info["state"] = _as_json(state)
        info["next_phase"] = None
        info["phased"] = config.implementation.phasing != "single"
        if info["phased"] and state.implementation == "finished":
            info["next_phase"] = next_phase(folder)
    except (HarnessError, OSError, ValueError) as exc:
        info["problem"] = redact(str(exc))
    return info


_BRANCH = re.compile(r"\bharness/[\w./-]*[\w-]")
_WITH_A_NEW_CAP = "Resume gives the ticket a new cap of review rounds, with this choice as a "
_EFFECTS = {
    "split_ticket": _WITH_A_NEW_CAP + "binding instruction. The harness does not split the "
    "ticket itself.",
    "change_approach": _WITH_A_NEW_CAP + "binding instruction to change the approach.",
    "amend_criteria": _WITH_A_NEW_CAP + "binding instruction. The harness does not change the "
    "ticket itself; edit the ticket file to change it.",
    "other": _WITH_A_NEW_CAP + "binding instruction.",
    "add_tickets": "The next run writes tickets for the missing requirements, implements and "
    "reviews them, and repeats the final check. Finished tickets stay finished.",
}


def _effect(record: EscalationRecord, proposal: Proposal) -> str:
    """What choosing `proposal` does, as PBH-45 defines it."""
    if proposal.action not in CLOSING_ACTIONS:
        return _EFFECTS[proposal.action]
    closable = [
        f.id
        for f in record.ledger
        if f.id in proposal.finding_ids and not f.id.startswith(("F-OBJ-", "F-RPT-"))
    ]
    closed = f"Closes: {', '.join(closable)}." if closable else "Closes no finding."
    kept = " Findings about failed checks and missing reports cannot be closed."
    if record.ticket is None:
        return (
            f"{closed}{kept} The next run repeats the final check and does not report these again."
        )
    return (
        f"{closed}{kept} If no blocking finding is left and the checks pass, the ticket is "
        "finished without another review round; otherwise it is worked on again."
    )


def _redacted(value: Any) -> Any:
    """`value` with every text in it redacted: they can carry command output."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redacted(item) for item in cast("list[object]", value)]
    if isinstance(value, dict):
        return {k: _redacted(v) for k, v in cast("dict[str, object]", value).items()}
    return value


def describe_escalation(record: EscalationRecord) -> dict[str, Any]:
    data = _redacted(record.model_dump(mode="json"))
    data["drift"] = record.ticket is None and record.kind == DRIFT
    data["branches"] = sorted(set(_BRANCH.findall(record.context)))
    for shown, proposal in zip(data["proposals"], record.proposals, strict=True):
        shown["effect"] = _effect(record, proposal)
    return data


def _as_json(state: ProjectState) -> dict[str, Any]:
    return {
        "increment": state.increment.id if state.increment else None,
        "approvals": state.approvals,
        "implementation": state.implementation,
        "epics": [
            {
                "id": e.id,
                "tickets": e.ticket_ids,
                "done": e.done,
                "pending": e.pending,
                "acceptance": e.acceptance,
                "gate": e.gate,
            }
            for e in state.epics
        ],
        "tickets": [
            {"id": p.ticket, "rounds": p.rounds, "summary": p.summary} for p in state.progress
        ],
        "in_review": [
            {
                "id": u.id,
                "rounds": u.rounds,
                "open": u.open_findings,
                "declined_rejected": u.declined_rejected,
            }
            for u in state.units_in_review
        ],
        "sessions": [
            {"unit": s.session.unit, "state": s.session.state, "rounds": s.rounds}
            for s in state.sessions
        ],
        "merges": [{"unit": m.unit, "status": m.status} for m in state.merges],
        "spend_latest": state.spend_latest,
        "spend_total": state.spend_total,
        "decisions": [
            {"ticket": d.ticket, "resolution": redact(d.resolution)} for d in state.decisions[-50:]
        ],
        "escalations": [describe_escalation(e) for e in state.escalations],
    }
