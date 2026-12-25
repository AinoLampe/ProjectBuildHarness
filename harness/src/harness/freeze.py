"""Spec freeze + content hashing (concept §8). Snapshots `concept.md` and
`guidelines.md` into an immutable, timestamped, content-hashed
`spec/.lock/<version>/` directory before any code is written, so stages 2/3
build against exactly what the user approved. Re-freezing after an upstream
change produces a new version and invalidates anything built on an older one.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

import yaml

from harness.contracts import CheckCommands
from harness.core.clock import Clock
from harness.core.errors import FolderError
from harness.folder import ProjectFolder

_VERSION_FORMAT = "%Y%m%dT%H%M%SZ"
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


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def freeze_spec(
    folder: ProjectFolder, clock: Clock, *, before_commit: Callable[[str], None] | None = None
) -> FrozenSpec:
    """Snapshot the current `concept.md` + `guidelines.md` into a new,
    immutable `spec/.lock/<version>/` directory. If a freeze already exists
    for this exact clock tick, a distinct suffixed version is used instead of
    overwriting it (T-390) — the frozen spec is immutable, but multiple
    freezes within the same second are not a conflict."""
    concept_text = folder.read_text(folder.spec_concept_md, required=True)
    guidelines_text = folder.read_text(folder.spec_guidelines_md, required=True)
    assert concept_text is not None and guidelines_text is not None  # required=True guarantees
    project_state_text = folder.read_text(folder.spec_project_state_md, required=False)

    requirements_text = folder.read_text(folder.spec_requirements_normalised_md, required=False)
    checks_text = folder.read_text(folder.spec_checks_yaml, required=False)

    version = _next_free_version(folder, clock.now().strftime(_VERSION_FORMAT))
    version_dir = folder.spec_lock_dir / version

    folder.write_text(version_dir / "concept.md", concept_text)
    folder.write_text(version_dir / "guidelines.md", guidelines_text)

    concept_hash = _sha256(concept_text)
    guidelines_hash = _sha256(guidelines_text)
    project_state_hash: str | None = None
    if project_state_text is not None:
        folder.write_text(version_dir / "project-state.md", project_state_text)
        project_state_hash = _sha256(project_state_text)
    requirements_hash: str | None = None
    if requirements_text is not None:
        folder.write_text(version_dir / "requirements-normalised.md", requirements_text)
        requirements_hash = _sha256(requirements_text)
    checks_hash: str | None = None
    if checks_text is not None:
        folder.write_text(version_dir / "checks.yaml", checks_text)
        checks_hash = _sha256(checks_text)
    if before_commit is not None:
        before_commit(version)
    # the manifest is written last: a version without it is incomplete (PBH-43)
    folder.write_json_atomic(
        version_dir / "manifest.json",
        {
            "version": version,
            "concept_hash": concept_hash,
            "guidelines_hash": guidelines_hash,
            "project_state_hash": project_state_hash,
            "requirements_hash": requirements_hash,
            "checks_hash": checks_hash,
        },
    )
    return FrozenSpec(
        version=version,
        concept_hash=concept_hash,
        guidelines_hash=guidelines_hash,
        project_state_hash=project_state_hash,
        requirements_hash=requirements_hash,
        checks_hash=checks_hash,
    )


def read_frozen(folder: ProjectFolder, version: str) -> FrozenSpecContent:
    """Read a previously frozen snapshot by version, verifying its content
    still matches the recorded hash (the frozen spec must never change)."""
    version_dir = folder.spec_lock_dir / version
    manifest = folder.read_json(version_dir / "manifest.json", required=True)
    concept_text = folder.read_text(version_dir / "concept.md", required=True)
    guidelines_text = folder.read_text(version_dir / "guidelines.md", required=True)
    assert concept_text is not None and guidelines_text is not None

    if _sha256(concept_text) != manifest["concept_hash"]:
        raise FolderError(f"frozen concept.md at {version_dir} no longer matches its hash")
    if _sha256(guidelines_text) != manifest["guidelines_hash"]:
        raise FolderError(f"frozen guidelines.md at {version_dir} no longer matches its hash")

    project_state_hash = manifest.get("project_state_hash")
    project_state_text = ""
    if project_state_hash is not None:
        text = folder.read_text(version_dir / "project-state.md", required=True)
        assert text is not None
        if _sha256(text) != project_state_hash:
            raise FolderError(
                f"frozen project-state.md at {version_dir} no longer matches its hash"
            )
        project_state_text = text

    requirements_hash = manifest.get("requirements_hash")
    requirements_text = ""
    if requirements_hash is not None:
        text = folder.read_text(version_dir / "requirements-normalised.md", required=True)
        assert text is not None
        if _sha256(text) != requirements_hash:
            raise FolderError(
                f"frozen requirements-normalised.md at {version_dir} no longer matches its hash"
            )
        requirements_text = text

    checks_hash = manifest.get("checks_hash")
    checks: CheckCommands | None = None
    if checks_hash is not None:
        checks_text = folder.read_text(version_dir / "checks.yaml", required=True)
        assert checks_text is not None
        if _sha256(checks_text) != checks_hash:
            raise FolderError(f"frozen checks.yaml at {version_dir} no longer matches its hash")
        checks = CheckCommands.model_validate(yaml.safe_load(checks_text))
    return FrozenSpecContent(
        version=version,
        concept_hash=manifest["concept_hash"],
        guidelines_hash=manifest["guidelines_hash"],
        project_state_hash=project_state_hash,
        concept_text=concept_text,
        guidelines_text=guidelines_text,
        project_state_text=project_state_text,
        requirements_hash=requirements_hash,
        requirements_text=requirements_text,
        checks_hash=checks_hash,
        checks=checks,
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
