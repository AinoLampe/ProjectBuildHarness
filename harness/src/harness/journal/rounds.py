"""Review rounds of the units, what is kept between them and what is done."""

from pathlib import Path
from typing import cast

from pydantic import BaseModel

from harness.contracts import ResolutionReport, ReviewFindings
from harness.folder import ProjectFolder
from harness.journal._store import UnitFile, serialised
from harness.journal.decisions import read_progress


class AcceptanceBaseline(BaseModel):
    """The first run of an epic's pending acceptance tests (T-670): they are
    written before the code, so a healthy baseline is red."""

    epic: str
    expected_red: bool
    output_tail: str = ""


def acceptance_baseline_path(folder: ProjectFolder, epic_id: str) -> Path:
    return folder.journal_epics_dir / epic_id / "acceptance-baseline.json"


@serialised
def write_acceptance_baseline(folder: ProjectFolder, baseline: AcceptanceBaseline) -> None:
    folder.write_json_atomic(
        acceptance_baseline_path(folder, baseline.epic), baseline.model_dump(mode="json")
    )


def read_acceptance_baseline(folder: ProjectFolder, epic_id: str) -> AcceptanceBaseline | None:
    raw = folder.read_json(acceptance_baseline_path(folder, epic_id), required=False)
    return AcceptanceBaseline.model_validate(raw) if raw else None


class RoundRecord(BaseModel):
    """One persisted review round of a unit (T-660)."""

    round: int
    report: ResolutionReport | None = None
    findings: ReviewFindings


# What the tree looked like before the current round's implementer call, kept
# until the round is recorded (PBH-42): a round that is run again after a failed
# call still shows the reviewer everything that was changed for it.
_ROUND_BASELINE = UnitFile("round-baseline.tmp")


def read_round_baseline(folder: ProjectFolder, unit_id: str) -> dict[str, tuple[int, int]] | None:
    raw = _ROUND_BASELINE.read(folder, unit_id)
    if raw is None:
        return None
    entries = cast("dict[str, list[int]]", raw)
    return {name: (mtime, size) for name, (mtime, size) in entries.items()}


def write_round_baseline(
    folder: ProjectFolder, unit_id: str, baseline: dict[str, tuple[int, int]]
) -> None:
    _ROUND_BASELINE.write(folder, unit_id, baseline)


def clear_round_baseline(folder: ProjectFolder, unit_id: str) -> None:
    _ROUND_BASELINE.clear(folder, unit_id)


# The commit holding an escalated parallel unit's code (PBH-45).
_KEPT_CODE = UnitFile("kept-code.json")


def read_kept_code(folder: ProjectFolder, unit_id: str) -> tuple[str, str] | None:
    """`(commit, decision key)` of the code kept for the unit, if any."""
    raw = _KEPT_CODE.read(folder, unit_id)
    if raw is None:
        return None
    entry = cast("dict[str, str]", raw)
    return entry["commit"], entry["basis"]


def write_kept_code(folder: ProjectFolder, unit_id: str, commit: str, basis: str) -> None:
    _KEPT_CODE.write(folder, unit_id, {"commit": commit, "basis": basis})


def clear_kept_code(folder: ProjectFolder, unit_id: str) -> None:
    _KEPT_CODE.clear(folder, unit_id)


# the unit's latest round was made in a parallel session, not in the project
_IN_SESSION = "rounds-in-session"


def mark_session_rounds(folder: ProjectFolder, unit_id: str, in_session: bool) -> None:
    path = folder.journal_unit_dir(unit_id) / _IN_SESSION
    if in_session:
        folder.write_text(path, "the latest round was made in a parallel session\n")
    else:
        path.unlink(missing_ok=True)


def rounds_from_session(folder: ProjectFolder, unit_id: str) -> bool:
    return (folder.journal_unit_dir(unit_id) / _IN_SESSION).is_file()


@serialised
def record_round(
    folder: ProjectFolder,
    unit_id: str,
    round_number: int,
    report: ResolutionReport | None,
    findings: ReviewFindings,
) -> None:
    """Persist a round: resolution (json + md) and review (json + md)."""
    paths = folder.journal_round_paths(unit_id, round_number)
    if report is not None:
        folder.write_json_atomic(paths.resolution_json, report.model_dump(mode="json"))
        folder.write_text(paths.resolution_md, report.render())
    else:
        folder.write_text(
            paths.resolution_md, "(no valid resolution report was produced this round)\n"
        )
    folder.write_json_atomic(paths.review_json, findings.model_dump(mode="json"))
    lines = [f"# Review round {round_number} — {findings.verdict}", "", findings.summary, ""]
    lines += [
        f"- {f.render()} [{f.status}]" + (f" ({f.note})" if f.note else "")
        for f in findings.findings
    ]
    folder.write_text(paths.review_md, "\n".join(lines) + "\n")


def read_rounds(folder: ProjectFolder, unit_id: str) -> list[RoundRecord]:
    """The unit's completed rounds, in order (a round counts once its
    review file exists)."""
    directory = folder.journal_unit_dir(unit_id)
    if not directory.is_dir():
        return []
    rounds: list[RoundRecord] = []
    for review_path in sorted(directory.glob("round-*-review.json")):
        number = int(review_path.name.split("-")[1])
        paths = folder.journal_round_paths(unit_id, number)
        findings = ReviewFindings.model_validate(folder.read_json(paths.review_json))
        raw_report = folder.read_json(paths.resolution_json, required=False)
        report = ResolutionReport.model_validate(raw_report) if raw_report else None
        rounds.append(RoundRecord(round=number, report=report, findings=findings))
    return rounds


def latest_round(folder: ProjectFolder, unit_id: str) -> RoundRecord | None:
    rounds = read_rounds(folder, unit_id)
    return rounds[-1] if rounds else None


def latest_archived_round(folder: ProjectFolder, unit_id: str) -> ReviewFindings | None:
    """The ledger of the newest archived round of `unit_id`, if any."""
    directory = folder.journal_unit_dir(unit_id)
    archives = sorted(
        directory.glob("archive-*"), key=lambda p: int(p.name.removeprefix("archive-"))
    )
    for archive in reversed(archives):
        reviews = sorted(
            archive.glob("round-*-review.json"), key=lambda p: int(p.name.split("-")[1])
        )
        if reviews:
            return ReviewFindings.model_validate(folder.read_json(reviews[-1]))
    return None


@serialised
def archive_rounds(folder: ProjectFolder, unit_id: str) -> None:
    """Move the unit's round files into `archive-NN/` (never delete) so a
    resolved escalation restarts the unit at round 1 with a fresh cap."""
    directory = folder.journal_unit_dir(unit_id)
    clear_round_baseline(folder, unit_id)
    files = sorted(directory.glob("round-[0-9]*")) if directory.is_dir() else []
    if not files:
        return
    index = 1 + sum(1 for p in directory.glob("archive-*") if p.is_dir())
    target = directory / f"archive-{index:02d}"
    target.mkdir(parents=True, exist_ok=True)
    for path in files:
        path.rename(target / path.name)


class ResumeState(BaseModel):
    """Which declared units are already done vs. still outstanding."""

    completed: list[str]
    incomplete: list[str]


def resume_state(
    folder: ProjectFolder, all_units: list[str], *, frozen_version: str | None = None
) -> ResumeState:
    """Reconstruct resume state: which of `all_units` already have a
    `progress.json` entry, and which (in declared order) do not.

    When `frozen_version` is given, an entry only counts as done if it was
    recorded against that exact frozen version (T-330) — a progress entry
    left over from a since-invalidated spec must not be treated as
    completed. Entries with no recorded `frozen_version` (pre-T-330) count
    as done regardless, preserving old journals' resumability."""
    done = {
        entry.ticket
        for entry in read_progress(folder)
        if frozen_version is None
        or entry.frozen_version is None
        or entry.frozen_version == frozen_version
    }
    completed = [unit for unit in all_units if unit in done]
    incomplete = [unit for unit in all_units if unit not in done]
    return ResumeState(completed=completed, incomplete=incomplete)
