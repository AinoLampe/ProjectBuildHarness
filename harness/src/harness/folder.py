"""Typed access to the project folder, which *is* the state (concept §3):
canonical paths, safe typed read/write, and the declared-IO guard enforcing
that a stage may only read its declared inputs and write its declared outputs.
"""

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness import shared_files
from harness.core.errors import FolderError
from harness.core.hashing import sha256_bytes

# hashes of what the harness wrote to the spec (PBH-78)
_WRITTEN = "written.json"


@dataclass(frozen=True)
class RoundPaths:
    resolution_json: Path
    resolution_md: Path
    review_json: Path
    review_md: Path


class ProjectFolder:
    """Canonical paths and typed read/write over a single project root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def requirements_md(self) -> Path:
        return self.root / "requirements.md"

    @property
    def instructions_md(self) -> Path:
        return self.root / "instructions.md"

    @property
    def harness_config_yaml(self) -> Path:
        return self.root / "harness.config.yaml"

    @property
    def spec_dir(self) -> Path:
        return self.root / "spec"

    @property
    def spec_concept_md(self) -> Path:
        return self.spec_dir / "concept.md"

    @property
    def spec_guidelines_md(self) -> Path:
        return self.spec_dir / "guidelines.md"

    @property
    def spec_checks_yaml(self) -> Path:
        return self.spec_dir / "checks.yaml"

    @property
    def spec_requirements_normalised_md(self) -> Path:
        return self.spec_dir / "requirements-normalised.md"

    @property
    def spec_requirements_normalised_json(self) -> Path:
        return self.spec_dir / "requirements-normalised.json"

    @property
    def spec_project_state_md(self) -> Path:
        return self.spec_dir / "project-state.md"

    @property
    def spec_project_state_json(self) -> Path:
        return self.spec_dir / "project-state.json"

    @property
    def spec_open_questions_md(self) -> Path:
        return self.spec_dir / "open-questions.md"

    @property
    def spec_interview_json(self) -> Path:
        """The saved steps of the Stage 1a interview."""
        return self.spec_dir / "interview.json"

    @property
    def spec_phasing_yaml(self) -> Path:
        return self.spec_dir / "phasing.yaml"

    @property
    def spec_tickets_dir(self) -> Path:
        return self.spec_dir / "tickets"

    @property
    def spec_tickets_overview_md(self) -> Path:
        return self.spec_tickets_dir / "000-overview.md"

    @property
    def tickets_zip(self) -> Path:
        return self.root / "tickets.zip"

    def epic_files(self) -> list[Path]:
        return sorted(self.spec_tickets_epics_dir.glob("E*.md"))

    def ticket_files(self) -> list[Path]:
        """The ticket files, without the overview."""
        overview = self.spec_tickets_overview_md.name
        return [p for p in sorted(self.spec_tickets_dir.glob("*.md")) if p.name != overview]

    @property
    def spec_tickets_epics_dir(self) -> Path:
        return self.spec_tickets_dir / "epics"

    def spec_epic_md(self, epic_id: str, slug: str) -> Path:
        """`spec/tickets/epics/E0N-<slug>.md` (T-640)."""
        return self.spec_tickets_epics_dir / f"{epic_id}-{slug}.md"

    def spec_epic_acceptance_dir(self, epic_id: str) -> Path:
        """Pending end-to-end acceptance tests of an epic (T-670): outside
        the target's test tree, so no check ever collects them."""
        return self.spec_tickets_epics_dir / epic_id / "acceptance"

    def tests_e2e_dir(self, epic_id: str) -> Path:
        """Where an epic's acceptance tests live once activated."""
        return self.root / "tests" / "e2e" / epic_id

    @property
    def spec_tickets_deferred_dir(self) -> Path:
        """Base directory for tickets written for a not-yet-active phase
        (T-540); tickets for phase `<id>` live under `<this>/<id>/`."""
        return self.spec_tickets_dir / "deferred"

    def spec_tickets_deferred_phase_dir(self, phase_id: str) -> Path:
        return self.spec_tickets_deferred_dir / phase_id

    @property
    def spec_lock_dir(self) -> Path:
        return self.spec_dir / ".lock"

    @property
    def spec_increment_json(self) -> Path:
        return self.spec_dir / "increment.json"

    @property
    def spec_history_dir(self) -> Path:
        return self.spec_dir / ".history"

    def spec_history_increment_dir(self, increment_id: str) -> Path:
        return self.spec_history_dir / increment_id

    @property
    def spec_invalidated_dir(self) -> Path:
        return self.spec_dir / ".invalidated"

    @property
    def journal_dir(self) -> Path:
        return self.root / "journal"

    @property
    def journal_decisions_md(self) -> Path:
        return self.journal_dir / "DECISIONS.md"

    @property
    def journal_decisions_json(self) -> Path:
        return self.journal_dir / "decisions.json"

    @property
    def journal_progress_md(self) -> Path:
        return self.journal_dir / "PROGRESS.md"

    @property
    def journal_progress_json(self) -> Path:
        return self.journal_dir / "progress.json"

    @property
    def journal_run_log(self) -> Path:
        return self.journal_dir / "run.log"

    @property
    def journal_gates_md(self) -> Path:
        return self.journal_dir / "GATES.md"

    @property
    def journal_gates_json(self) -> Path:
        return self.journal_dir / "gates.json"

    @property
    def journal_escalations_md(self) -> Path:
        return self.journal_dir / "ESCALATIONS.md"

    @property
    def journal_escalations_json(self) -> Path:
        return self.journal_dir / "escalations.json"

    @property
    def journal_merges_json(self) -> Path:
        return self.journal_dir / "merges.json"

    @property
    def journal_sessions_json(self) -> Path:
        return self.journal_dir / "sessions.json"

    @property
    def journal_tickets_dir(self) -> Path:
        return self.journal_dir / "tickets"

    @property
    def journal_epics_dir(self) -> Path:
        return self.journal_dir / "epics"

    def journal_unit_dir(self, unit_id: str) -> Path:
        """Round artifacts of one unit: `journal/tickets/<T-0NN>/`; epic
        units (`E0N::<name>`) map to `journal/epics/<E0N>/<name>/` (T-670)."""
        if "::" in unit_id:
            epic_id, name = unit_id.split("::", 1)
            return self.journal_epics_dir / epic_id / name
        return self.journal_tickets_dir / unit_id

    def journal_round_paths(self, unit_id: str, round_number: int) -> "RoundPaths":
        directory = self.journal_unit_dir(unit_id)
        stem = f"round-{round_number:02d}"
        return RoundPaths(
            resolution_json=directory / f"{stem}-resolution.json",
            resolution_md=directory / f"{stem}-resolution.md",
            review_json=directory / f"{stem}-review.json",
            review_md=directory / f"{stem}-review.md",
        )

    def resolve_project_path(self, path: Path) -> Path:
        """A configured path (e.g. `project.concept_draft`) resolved against
        the project root; absolute paths are kept."""
        return path if path.is_absolute() else self.root / path

    @property
    def src_dir(self) -> Path:
        return self.root / "src"

    def read_text(self, path: Path, *, required: bool = True) -> str | None:
        try:
            return shared_files.read_text(path)
        except OSError as exc:
            if required:
                raise FolderError(f"required file is missing or unreadable: {path}") from exc
            return None

    def write_text(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._note_written(path, content)
        path.write_text(content, encoding="utf-8")

    def written_hashes(self) -> dict[str, str]:
        """What the harness last wrote to each file of the spec, as `content_hash`
        of it, by path in the project: a file that differs was changed by
        somebody else (PBH-78)."""
        return self.read_json(self.journal_dir / _WRITTEN, required=False) or {}

    def note_moved(self, source: Path, destination: Path) -> None:
        """The harness renamed a file of the spec: its hash goes along."""
        hashes = self.written_hashes()
        known = hashes.pop(source.relative_to(self.root).as_posix(), None)
        if known is not None:
            hashes[destination.relative_to(self.root).as_posix()] = known
            self.write_json_atomic(self.journal_dir / _WRITTEN, hashes)

    def _note_written(self, path: Path, content: str) -> None:
        if not path.is_relative_to(self.spec_dir):
            return
        parts = path.relative_to(self.spec_dir).parts
        if any(part.startswith(".") for part in parts):  # frozen and set aside
            return
        hashes = self.written_hashes()
        hashes[path.relative_to(self.root).as_posix()] = content_hash(content.encode("utf-8"))
        self.write_json_atomic(self.journal_dir / _WRITTEN, hashes)

    def append_text(self, path: Path, content: str) -> None:
        """Append `content` without ever reading the file's existing
        contents — O(1) per call and immune to a crash mid-read corrupting
        the read-modify-write cycle (T-390)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(content)

    def read_json(self, path: Path, *, required: bool = True) -> Any:
        text = self.read_text(path, required=required)
        if text is None:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise FolderError(f"{path} is not valid JSON: {exc}") from exc

    def write_text_atomic(self, path: Path, content: str) -> None:
        """Write `content` to `path` via a same-directory temp file + atomic
        `os.replace`, so a crash mid-write leaves either the old or the new
        content — never a truncated file (T-390)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        temp_path.write_text(content, encoding="utf-8")
        shared_files.replace(temp_path, path)

    def write_json_atomic(self, path: Path, data: Any) -> None:
        """Like `write_text_atomic`, for JSON."""
        self.write_text_atomic(path, json.dumps(data, indent=2))

    def declared_io(self, *, inputs: list[Path], outputs: list[Path]) -> "DeclaredIOGuard":
        return DeclaredIOGuard(self, inputs=inputs, outputs=outputs)


def content_hash(data: bytes) -> str:
    """A hash of a text file's content; line ends do not count."""
    return sha256_bytes(data.replace(b"\r\n", b"\n"))


class DeclaredIOGuard:
    """Restricts a stage to exactly its declared input/output files.

    Reading anything outside `inputs`, or writing anything outside `outputs`,
    raises `FolderError` — "a stage may only read the input files it declares
    and may only write the output files it declares" (concept §3).
    """

    def __init__(self, folder: ProjectFolder, *, inputs: list[Path], outputs: list[Path]) -> None:
        self._folder = folder
        self._inputs = {p.resolve() for p in inputs}
        self._outputs = {p.resolve() for p in outputs}

    def read_text(self, path: Path, *, required: bool = True) -> str | None:
        if path.resolve() not in self._inputs:
            raise FolderError(f"undeclared read: {path} is not a declared input")
        return self._folder.read_text(path, required=required)

    def read_json(self, path: Path, *, required: bool = True) -> Any:
        if path.resolve() not in self._inputs:
            raise FolderError(f"undeclared read: {path} is not a declared input")
        return self._folder.read_json(path, required=required)

    def write_text(self, path: Path, content: str) -> None:
        if path.resolve() not in self._outputs:
            raise FolderError(f"undeclared write: {path} is not a declared output")
        self._folder.write_text(path, content)

    def write_text_atomic(self, path: Path, content: str) -> None:
        if path.resolve() not in self._outputs:
            raise FolderError(f"undeclared write: {path} is not a declared output")
        self._folder.write_text_atomic(path, content)
