"""Increments and archiving: what belongs to the current build, and moving
earlier results out of the way. Nothing is ever deleted."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from harness.artifacts import rebuilt_from, stage_artifacts
from harness.completion import set_aside_results, unfinished_stages
from harness.core.clock import Clock, archive_stamp
from harness.core.errors import EscalationRequired
from harness.core.hashing import sha256_text
from harness.folder import ProjectFolder, content_hash
from harness.freeze import differs_from_spec, freeze_spec, latest_version, read_frozen
from harness.journal import (
    BUILD_FILE,
    DecisionRecord,
    IncrementRecord,
    edited_before_rerun,
    next_increment_id,
    open_escalations,
    read_increment,
    record_decision,
    set_edited_before_rerun,
    write_increment,
)
from harness.stages.guidelines import sync_checks_yaml


@dataclass(frozen=True)
class SpecArchive:
    folder: ProjectFolder
    clock: Clock
    on_notice: Callable[[str], None]

    def ensure_increment(self) -> IncrementRecord:
        """Every run belongs to exactly one increment, identified by the
        content hash of `requirements.md` (T-620): none yet -> `inc-0001`;
        same hash -> continue; changed hash -> archive the previous spec and
        start the next increment (refused while an escalation is open)."""
        requirements_hash = sha256_text(self.folder.read_text(self.folder.requirements_md) or "")
        current = read_increment(self.folder)
        if current is None:
            record = IncrementRecord(
                id=next_increment_id(self.folder),
                requirements_sha256=requirements_hash,
                started_at=self.clock.now(),
            )
            write_increment(self.folder, record)
            self.on_notice(f"starting increment {record.id}")
            return record
        if current.requirements_sha256 == requirements_hash:
            return current
        return self._start_new_increment(current, requirements_hash)

    def _start_new_increment(self, old: IncrementRecord, new_hash: str) -> IncrementRecord:
        pending = open_escalations(self.folder)
        if pending:
            listing = "; ".join(f"[{e.kind}] {e.ticket or 'run'}" for e in pending)
            raise EscalationRequired(
                "requirements.md changed, but open escalation(s) must be resolved before a new "
                f"increment can start: {listing} (use `harness resolve`)"
            )
        archive = self.folder.spec_history_increment_dir(old.id)
        journal = self.folder.journal_dir
        for path in (
            *(p for stage in stage_artifacts(self.folder).values() for p in stage.all_files),
            self.folder.spec_lock_dir,
            journal / BUILD_FILE,
            journal / "concept-change.json",
            journal / "edited-before-rerun.json",
            journal / "PROGRESS.md",
            journal / "progress.json",
            journal / "tickets",
            journal / "epics",
        ):
            self._move_into(archive, path, path.relative_to(self.folder.root).as_posix())
        archived = old.model_copy(update={"status": "archived"})
        self.folder.write_json_atomic(archive / "increment.json", archived.model_dump(mode="json"))
        new = IncrementRecord(
            id=next_increment_id(self.folder),
            requirements_sha256=new_hash,
            started_at=self.clock.now(),
        )
        write_increment(self.folder, new)
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict="requirements.md changed since the previous increment",
                resolution=f"requirements changed: increment {new.id} started, {old.id} archived",
                reasoning=(
                    "a changed requirements document is a new increment (concept §1); the "
                    f"previous spec is archived under spec/.history/{old.id}/ and the project "
                    "folder (src/, tests/) is the next survey's input"
                ),
            ),
        )
        self.on_notice(f"starting increment {new.id}")
        return new

    def ensure_frozen(self) -> str:
        """Freeze the spec if nothing is frozen yet; if a frozen version
        already exists, compare it against the *current* concept/guidelines
        content and re-freeze — invalidating downstream outputs — only if
        they no longer match (T-330, concept §8/§16). An unchanged spec
        reuses the existing version (idempotent)."""
        sync_checks_yaml(self.folder)  # a hand-edited guidelines gate can change them (T-700)
        current_version = latest_version(self.folder)
        if current_version is None:
            return freeze_spec(self.folder, self.clock).version

        frozen = read_frozen(self.folder, current_version)
        if not differs_from_spec(frozen, self.folder):
            return current_version

        # invalidate before the freeze is committed: an interruption in between
        # leaves an incomplete freeze, and the next run does both again (PBH-43)
        return freeze_spec(
            self.folder,
            self.clock,
            before_commit=lambda new: self._invalidate_downstream_of_freeze(current_version, new),
        ).version

    def _invalidate_downstream_of_freeze(self, old_version: str, new_version: str) -> None:
        """Move tickets and `tickets.zip` aside into
        `spec/.invalidated/<new_version>/` — never delete — because they
        were built against a frozen spec that no longer matches what's on
        disk (T-330). Stage 2 will regenerate them against the new freeze;
        any Stage-3 progress recorded against `old_version` no longer
        counts as done (`resume_state(..., frozen_version=...)`, T-330)."""
        self.move_stages_aside(new_version, ["tickets"])
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict=f"concept/guidelines changed after spec was frozen as {old_version}",
                resolution=(
                    f"re-froze as {new_version}; prior tickets/implementation progress for "
                    f"{old_version} invalidated (moved aside, not deleted) and will be rebuilt"
                ),
                reasoning=(
                    "the frozen spec is the build's source of truth (concept §8); once it "
                    "drifts from what's on disk, everything built against the old version "
                    "must be treated as stale rather than silently reused (concept §16)"
                ),
            ),
        )

    def _move_aside(self, version: str, path: Path, name: str) -> None:
        self._move_into(self.folder.spec_invalidated_dir / version, path, name)

    def _move_into(self, directory: Path, path: Path, name: str) -> None:
        """Move `path` to `directory/name` — never delete (concept §16)."""
        if not path.exists():
            return
        destination = directory / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(destination))

    def move_stages_aside(self, version: str, stages: list[str]) -> None:
        artifacts = stage_artifacts(self.folder)
        for stage in stages:
            for path in artifacts[stage].moved_on_rebuild:
                self._move_aside(version, path, path.name)

    def invalidate_from(self, stage: str) -> None:
        """Force a full regeneration from `stage` onward, for `harness run
        --from <stage>` (T-330, concept §17): move `stage`'s artifact(s) —
        and everything they gate — aside into `spec/.invalidated/`, never
        deleting. The next `run()` regenerates them; re-freezing (and its
        own downstream invalidation) happens automatically once the concept/
        guidelines content actually changes."""
        # what an interrupted stage had written is looked at for edits first
        for unfinished in unfinished_stages(self.folder):
            self.set_aside_partial_output(unfinished)
        version = f"manual-{archive_stamp(self.clock.now())}"
        self.move_stages_aside(version, rebuilt_from(stage))
        if stage == "implement":
            set_aside_results(self.folder, self.folder.spec_invalidated_dir / version)

    def set_aside_rejected_tickets(self) -> None:
        """Ticket files of a rejected attempt must not mix with the new ones."""
        version = f"rejected-{archive_stamp(self.clock.now(), microseconds=True)}"
        self.move_stages_aside(version, ["tickets"])
        self.on_notice(f"the rejected tickets are in spec/.invalidated/{version}/")

    def set_aside_partial_output(self, stage: str) -> None:
        """An interrupted stage (PBH-43) starts over; what it had written is
        moved to `spec/.invalidated/`, never deleted."""
        folder = self.folder
        artifacts = stage_artifacts(folder).get(stage)
        outputs = artifacts.outputs if artifacts else ()
        version = f"interrupted-{archive_stamp(self.clock.now())}"
        partial = [path for path in outputs if path.exists()]
        if not partial:
            return
        written = folder.written_hashes()
        named: list[str] = []
        edited = edited_before_rerun(folder, stage)
        for path in partial:
            for file in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if not file.is_file():
                    continue
                name = file.relative_to(folder.root).as_posix()
                if (
                    name == folder.tickets_zip.name
                    or name not in written
                    and (file.name.startswith(".") or name.endswith("~"))
                    or written.get(name) == content_hash(file.read_bytes())
                ):
                    named.append(name)
                else:
                    moved = (Path(version) / file.relative_to(path.parent)).as_posix()
                    if name in written:
                        named.append(f"{name} (changed after the stage wrote it)")
                        edited.append(f"your version of {name} is in spec/.invalidated/{moved}")
                    else:  # an older harness, or a file it did not write
                        named.append(f"{name} (no record of the stage writing it)")
                        edited.append(f"what may be your {name} is in spec/.invalidated/{moved}")
        set_edited_before_rerun(folder, stage, edited)
        for path in partial:
            self._move_aside(version, path, path.name)
        self.on_notice(
            f"the {stage} stage did not finish last time and runs again; moved to "
            f"spec/.invalidated/{version}/: {', '.join(named)}"
        )
