"""Spec freeze + content hashing (concept §8). Snapshots `concept.md` and
`guidelines.md` into an immutable, timestamped, content-hashed
`spec/.lock/<version>/` directory before any code is written, so stages 2/3
build against exactly what the user approved. Re-freezing after an upstream
change produces a new version and invalidates anything built on an older one.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from harness.contracts import CheckCommands
from harness.core.clock import Clock, archive_stamp
from harness.core.errors import FolderError
from harness.core.hashing import sha256_text
from harness.folder import ProjectFolder

_MAX_COLLISION_SUFFIXES = 99


@dataclass(frozen=True)
class FrozenSpec:
    version: str
    concept_hash: str
    guidelines_hash: str
    project_state_hash: str | None = None
    # the normalised requirements (T-680); `None` for specs frozen without them
    requirements_hash: str | None = None
    # the declared check commands (T-700); `None` for specs frozen without them
    checks_hash: str | None = None


@dataclass(frozen=True, kw_only=True)
class FrozenSpecContent(FrozenSpec):
    concept_text: str
    guidelines_text: str
    project_state_text: str = ""
    requirements_text: str = ""
    checks: CheckCommands | None = None


def _next_free_version(folder: ProjectFolder, base_version: str) -> str:
    """`base_version` if free, otherwise `<base_version>-02`, `-03`, ... —
    two freezes within the same clock tick (e.g. an unadvanced `FrozenClock`,
    or a fast re-freeze) must not collide (T-390)."""
    candidate = base_version
    suffix = 2
    while (folder.spec_lock_dir / candidate).exists():
        if suffix > _MAX_COLLISION_SUFFIXES:
            raise FolderError(f"exhausted collision suffixes for frozen version {base_version!r}")
        candidate = f"{base_version}-{suffix:02d}"
        suffix += 1
    return candidate


@dataclass(frozen=True)
class _Document:
    """One file of the spec that a freeze takes a copy of."""

    name: str  # in `spec/.lock/<version>/`
    source: Callable[[ProjectFolder], Path]
    key: str  # of its hash in the manifest
    required: bool = False


_DOCUMENTS = (
    _Document("concept.md", lambda f: f.spec_concept_md, "concept_hash", required=True),
    _Document("guidelines.md", lambda f: f.spec_guidelines_md, "guidelines_hash", required=True),
    _Document("project-state.md", lambda f: f.spec_project_state_md, "project_state_hash"),
    _Document(
        "requirements-normalised.md",
        lambda f: f.spec_requirements_normalised_md,
        "requirements_hash",
    ),
    _Document("checks.yaml", lambda f: f.spec_checks_yaml, "checks_hash"),
)


def _hash(text: str | None) -> str | None:
    return None if text is None else sha256_text(text)


def differs_from_spec(frozen: FrozenSpec, folder: ProjectFolder) -> bool:
    """Whether a file of the spec is no longer what `frozen` holds."""
    changed = False
    for document in _DOCUMENTS:
        text = folder.read_text(document.source(folder), required=False)
        if document.required:
            text = text or ""
        changed = changed or _hash(text) != getattr(frozen, document.key)
    return changed


def freeze_spec(
    folder: ProjectFolder, clock: Clock, *, before_commit: Callable[[str], None] | None = None
) -> FrozenSpec:
    """Snapshot the current `concept.md` + `guidelines.md` into a new,
    immutable `spec/.lock/<version>/` directory. If a freeze already exists
    for this exact clock tick, a distinct suffixed version is used instead of
    overwriting it (T-390) — the frozen spec is immutable, but multiple
    freezes within the same second are not a conflict."""
    texts = [
        folder.read_text(document.source(folder), required=document.required)
        for document in _DOCUMENTS
    ]
    version = _next_free_version(folder, archive_stamp(clock.now()))
    version_dir = folder.spec_lock_dir / version

    hashes: dict[str, str | None] = {}
    for document, text in zip(_DOCUMENTS, texts, strict=True):
        if text is not None:
            folder.write_text(version_dir / document.name, text)
        hashes[document.key] = _hash(text)
    if before_commit is not None:
        before_commit(version)
    # the manifest is written last: a version without it is incomplete (PBH-43)
    folder.write_json_atomic(version_dir / "manifest.json", {"version": version, **hashes})
    return FrozenSpec(
        version=version,
        concept_hash=sha256_text(texts[0] or ""),
        guidelines_hash=sha256_text(texts[1] or ""),
        project_state_hash=hashes["project_state_hash"],
        requirements_hash=hashes["requirements_hash"],
        checks_hash=hashes["checks_hash"],
    )


def read_frozen(folder: ProjectFolder, version: str) -> FrozenSpecContent:
    """Read a previously frozen snapshot by version, verifying its content
    still matches the recorded hash (the frozen spec must never change)."""
    version_dir = folder.spec_lock_dir / version
    manifest = folder.read_json(version_dir / "manifest.json", required=True)
    # a missing required file is reported before a changed one
    for document in _DOCUMENTS:
        if document.required:
            folder.read_text(version_dir / document.name, required=True)
    texts: dict[str, str] = {}
    for document in _DOCUMENTS:
        expected = manifest[document.key] if document.required else manifest.get(document.key)
        if expected is None and not document.required:
            continue
        text = folder.read_text(version_dir / document.name, required=True)
        assert text is not None  # required=True guarantees
        if sha256_text(text) != expected:
            raise FolderError(f"frozen {document.name} at {version_dir} no longer matches its hash")
        texts[document.key] = text
    checks_text = texts.get("checks_hash")
    return FrozenSpecContent(
        version=version,
        concept_hash=manifest["concept_hash"],
        guidelines_hash=manifest["guidelines_hash"],
        project_state_hash=manifest.get("project_state_hash"),
        requirements_hash=manifest.get("requirements_hash"),
        checks_hash=manifest.get("checks_hash"),
        concept_text=texts["concept_hash"],
        guidelines_text=texts["guidelines_hash"],
        project_state_text=texts.get("project_state_hash", ""),
        requirements_text=texts.get("requirements_hash", ""),
        checks=None
        if checks_text is None
        else CheckCommands.model_validate(yaml.safe_load(checks_text)),
    )


def latest_version(folder: ProjectFolder) -> str | None:
    """The most recently frozen version, or `None` if nothing has been
    frozen yet. Timestamp version strings sort lexicographically by time."""
    if not folder.spec_lock_dir.exists():
        return None
    versions = sorted(
        p.name for p in folder.spec_lock_dir.iterdir() if (p / "manifest.json").is_file()
    )
    return versions[-1] if versions else None


def is_stale(folder: ProjectFolder, version: str) -> bool:
    """True if `version` is not the latest frozen snapshot — i.e. an
    upstream stage has been re-run and re-frozen since, invalidating
    anything downstream that was built against `version`."""
    return latest_version(folder) != version
