"""The project's state for the run page (PBH-32), from `harness.state`."""

from pathlib import Path
from typing import Any

from harness import config_store
from harness.config import load_config
from harness.core.errors import HarnessError
from harness.folder import ProjectFolder
from harness.interview_progress import load_progress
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
        info["state"] = _as_json(read_state(folder, config))
    except (HarnessError, OSError, ValueError) as exc:
        info["problem"] = str(exc)
    return info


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
            {"ticket": d.ticket, "resolution": d.resolution} for d in state.decisions[-50:]
        ],
        "escalations": [e.model_dump(mode="json") for e in state.escalations],
    }
