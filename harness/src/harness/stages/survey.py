"""Stage 0b — project survey (concept §6.0.2): turn the project folder into
a declared, frozen input artifact, `spec/project-state.md` (+ `.json`), so
the concept, guidelines and tickets stages see what already exists.

Declared inputs: `requirements.md` plus **the project tree**, read through
the inventory walker (`build_inventory`) — the one declared-input exception
in concept v1.1 §5. Outputs: the two survey files (and the decision
journals, when a decision is recorded).
"""

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from harness.adapters.coding import InspectorAdapter
from harness.contracts import (
    Inventory,
    ProjectSurvey,
    SurveySummary,
    parse_structured,
)
from harness.core.clock import Clock
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.journal import DecisionRecord, record_decision
from harness.prompts import DEFAULT_TEMPLATE_VERSION, render_prompt
from harness.stages.base import StageResult, declared_io_for

# Files/directories at the project root that belong to the harness itself.
HARNESS_OWNED = frozenset(
    {
        "requirements.md",
        "instructions.md",
        "harness.config.yaml",
        "spec",
        "journal",
        "tickets.zip",
        ".git",  # version-control metadata is not project content
    }
)
DEFAULT_EXCLUDES = frozenset(
    {
        "spec",
        "journal",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
    }
)
_MANIFESTS = (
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
_CHECKS_BY_MANIFEST = {
    "pyproject.toml": ["pytest", "ruff check .", "pyright"],
    "package.json": ["npm test"],
    "Cargo.toml": ["cargo test", "cargo clippy"],
    "go.mod": ["go test ./..."],
    "pom.xml": ["mvn test"],
    "Gemfile": ["bundle exec rake test"],
}
_LANGUAGES = {
    ".py": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".rb": "Ruby",
    ".php": "PHP",
    ".c": "C",
    ".h": "C",
    ".cpp": "C++",
    ".cs": "C#",
    ".swift": "Swift",
    ".sh": "Shell",
}
_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "e2e"})


def is_greenfield(root: Path) -> bool:
    """True when `root` holds nothing but harness-owned files."""
    return all(entry.name in HARNESS_OWNED for entry in root.iterdir()) if root.is_dir() else True


def _walk(root: Path, exclude: frozenset[str]) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in exclude for part in relative.parts):
            continue
        if path.is_file():
            files.append(path)
    return files


def _count_lines(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        return 0


def build_inventory(root: Path, *, exclude: frozenset[str] = DEFAULT_EXCLUDES) -> Inventory:
    """A deterministic inventory of `root` (same tree -> same result)."""
    files = _walk(root, exclude)
    directories: Counter[str] = Counter()
    root_files: list[str] = []
    languages: Counter[str] = Counter()
    manifests: set[str] = set()
    test_dirs: set[str] = set()
    total_lines = 0
    for path in files:
        relative = path.relative_to(root)
        parts = relative.parts
        if len(parts) == 1:
            root_files.append(parts[0])
        else:
            directories[parts[0]] += 1
        if path.name in _MANIFESTS:
            manifests.add(relative.as_posix())
        for index, part in enumerate(parts[:-1]):
            if part in _TEST_DIR_NAMES:
                test_dirs.add("/".join(parts[: index + 1]))
        language = _LANGUAGES.get(path.suffix.lower())
        if language is not None:
            languages[language] += 1
        total_lines += _count_lines(path)
    source_total = sum(languages.values())
    prior = root / "spec" / ".history"
    prior_increments = (
        sorted(p.name for p in prior.iterdir() if p.is_dir()) if prior.is_dir() else []
    )
    return Inventory(
        directories=dict(sorted(directories.items())),
        root_files=sorted(root_files),
        languages={
            lang: round(count / source_total, 3) for lang, count in sorted(languages.items())
        },
        manifests=sorted(manifests),
        test_dirs=sorted(test_dirs),
        total_files=len(files),
        total_lines=total_lines,
        prior_increments=prior_increments,
    )


def detect_suggested_checks(inventory: Inventory) -> list[str]:
    """Commands implied by the manifests found (consumed by T-700)."""
    suggested: list[str] = []
    for manifest in inventory.manifests:
        for command in _CHECKS_BY_MANIFEST.get(Path(manifest).name, []):
            if command not in suggested:
                suggested.append(command)
    return suggested


def render_inventory_md(inventory: Inventory) -> str:
    lines = [
        f"- Files: {inventory.total_files}, lines: {inventory.total_lines}",
        "- Languages: "
        + (", ".join(f"{k} {v:.0%}" for k, v in inventory.languages.items()) or "(none)"),
        "- Manifests: " + (", ".join(inventory.manifests) or "(none)"),
        "- Test directories: " + (", ".join(inventory.test_dirs) or "(none)"),
        "- Prior increments: " + (", ".join(inventory.prior_increments) or "(none)"),
        "- Root files: " + (", ".join(inventory.root_files) or "(none)"),
        "- Directories (file counts):",
    ]
    lines += [f"  - {name}/ — {count}" for name, count in inventory.directories.items()]
    return "\n".join(lines)


def render_project_state_md(survey: ProjectSurvey) -> str:
    if survey.mode == "greenfield":
        return (
            "# Project state\n\nMode: greenfield — the project folder contains no existing "
            "project; everything is built from scratch.\n"
        )
    summary = survey.summary
    sections = [
        ("Architecture", summary.architecture),
        ("Main components", summary.main_components),
        ("Conventions observed", summary.conventions),
        ("Entry points", summary.entry_points),
        ("Test / build commands", summary.test_build_commands),
        ("Risks and constraints for new work", summary.risks),
    ]
    parts = [
        "# Project state\n\nMode: existing — new work builds on the project below.\n",
        "## Inventory\n\n" + render_inventory_md(survey.inventory) + "\n",
    ]
    parts += [f"## {title}\n\n{text or '(not summarised)'}\n" for title, text in sections]
    if survey.suggested_checks:
        parts.append(
            "## Detected check commands\n\n"
            + "\n".join(f"- `{c}`" for c in survey.suggested_checks)
        )
    return "\n".join(parts) + "\n"


def read_survey_mode(folder: ProjectFolder) -> str | None:
    """The survey's mode from `project-state.json`, or `None` if absent."""
    data: object = folder.read_json(folder.spec_project_state_json, required=False)
    if isinstance(data, dict):
        mode = cast("dict[str, object]", data).get("mode")
        return str(mode) if mode is not None else None
    return None


@dataclass
class SurveyStage:
    folder: ProjectFolder
    clock: Clock
    mode: str = "auto"
    prompt_version: str = DEFAULT_TEMPLATE_VERSION
    template_dir: Path | None = None
    regeneration_feedback: str | None = None

    @property
    def inputs(self) -> list[Path]:
        # the project tree is read through `build_inventory`, not the guard
        return [self.folder.requirements_md, self.folder.spec_requirements_normalised_md]

    @property
    def outputs(self) -> list[Path]:
        return [
            self.folder.spec_project_state_md,
            self.folder.spec_project_state_json,
            self.folder.journal_decisions_md,
            self.folder.journal_decisions_json,
        ]

    def _decide(self, conflict: str, resolution: str) -> None:
        record_decision(
            self.folder,
            DecisionRecord(
                timestamp=self.clock.now(),
                ticket=None,
                conflict=conflict,
                resolution=resolution,
                reasoning="explicit project.mode overrides detection (T-610)",
            ),
        )

    def run(
        self, folder: ProjectFolder, adapter: InspectorAdapter, rendered_prompt: str
    ) -> StageResult:
        guard = declared_io_for(self, folder)
        detected_greenfield = is_greenfield(folder.root)
        effective_greenfield = (
            detected_greenfield if self.mode == "auto" else self.mode == "greenfield"
        )
        if self.mode != "auto" and effective_greenfield != detected_greenfield:
            self._decide(
                f"project.mode={self.mode} contradicts the detected folder state "
                f"({'greenfield' if detected_greenfield else 'existing'})",
                f"treating the folder as {self.mode}",
            )

        inventory = build_inventory(folder.root)
        if effective_greenfield:
            survey = ProjectSurvey(mode="greenfield", inventory=inventory)
        else:
            # the normalised form (T-680) when Stage 0a produced one
            requirements = (
                guard.read_text(folder.spec_requirements_normalised_md, required=False)
                or guard.read_text(folder.requirements_md)
                or ""
            )
            prompt = render_prompt(
                "survey_summarise",
                self.prompt_version,
                {"inventory": render_inventory_md(inventory), "requirements": requirements},
                template_dir=self.template_dir,
            )
            if self.regeneration_feedback is not None:
                prompt += (
                    "\n\n## Human feedback from a rejected prior attempt — address it:\n"
                    f"{self.regeneration_feedback}"
                )
            result = adapter.inspect(prompt)
            try:
                if not result.success:
                    raise StageError("survey agent reported failure")
                summary = parse_structured(result.summary, SurveySummary)
            except StageError as exc:
                summary = SurveySummary()
                self._decide(
                    f"the survey summary was missing or invalid ({exc})",
                    "wrote an empty summary; the inventory is still reported",
                )
            survey = ProjectSurvey(
                mode="existing",
                inventory=inventory,
                summary=summary,
                suggested_checks=detect_suggested_checks(inventory),
            )

        guard.write_text(folder.spec_project_state_md, render_project_state_md(survey))
        guard.write_text(
            folder.spec_project_state_json,
            json.dumps(survey.model_dump(mode="json"), indent=2, sort_keys=True),
        )
        return StageResult(
            outputs_written=[folder.spec_project_state_md, folder.spec_project_state_json]
        )
