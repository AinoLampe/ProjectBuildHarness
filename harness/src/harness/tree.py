"""Which files of a project folder are its own content (PBH-67). The survey,
the change detection of the implementation stage and the protection of the
harness's files share these rules."""

import os
from collections.abc import Iterator
from pathlib import Path

# what the harness writes into `spec/`; anything else there is the project's
HARNESS_SPEC_ENTRIES = frozenset(
    {
        "concept.md",
        "guidelines.md",
        "checks.yaml",
        "phasing.yaml",
        "open-questions.md",
        "interview.json",
        "project-state.md",
        "project-state.json",
        "requirements-normalised.md",
        "requirements-normalised.json",
        "increment.json",
        "tickets",
        ".lock",
        ".history",
        ".invalidated",
    }
)
# tool caches, environments and version control: ignored at any depth
_ANYWHERE = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
    }
)
# the harness's own, only directly in the project root
_AT_ROOT = frozenset({"journal", "harness.config.yaml"})
# build output, in the project root or beside a package's manifest; elsewhere a
# directory of this name is taken to be code
_BUILD_OUTPUT: frozenset[str] = frozenset({"dist", "build", "target"})
MANIFESTS = (
    "pyproject.toml",
    "setup.py",
    "requirements.txt",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "Gemfile",
    "composer.json",
    "Makefile",
)


def is_harness_spec_entry(name: str) -> bool:
    # temporary files of an atomic write
    return name in HARNESS_SPEC_ENTRIES or (name.startswith(".") and name.endswith(".tmp"))


def has_own_spec_folder(root: Path) -> bool:
    """Whether the project has a `spec` folder of its own, where the harness
    writes too."""
    spec = root / "spec"
    # hidden files (`.DS_Store`, editor swap files) are nobody's specification
    return spec.is_dir() and any(
        not p.name.startswith(".") and not is_harness_spec_entry(p.name) for p in spec.iterdir()
    )


def project_files(root: Path) -> Iterator[Path]:
    """The files of the project under `root`. Ignored directories are not
    walked into."""
    for directory, subdirs, files in os.walk(root):
        here = Path(directory)
        at_root = here == root
        ignored = set(_ANYWHERE)
        if at_root:
            ignored |= _AT_ROOT
        # build output is a directory; a file of such a name is the project's
        packaged = at_root or any(name in MANIFESTS for name in files)
        output: frozenset[str] = _BUILD_OUTPUT if packaged else frozenset()
        own_spec = here == root / "spec"

        subdirs[:] = [
            d
            for d in subdirs
            if d not in ignored and d not in output and not (own_spec and is_harness_spec_entry(d))
        ]
        for name in files:
            if name not in ignored and not (own_spec and is_harness_spec_entry(name)):
                yield here / name
