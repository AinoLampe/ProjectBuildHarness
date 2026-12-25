"""Guideline-declared check commands and root-wide change detection (T-700)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from harness.adapters.claude_code import ReviewResult
from harness.adapters.text import GenerationResult, TokenUsage
from harness.cli import app
from harness.contracts import CheckCommands, Epic
from harness.core.clock import FrozenClock
from harness.core.errors import StageError
from harness.folder import ProjectFolder
from harness.freeze import freeze_spec, read_frozen
from harness.journal import read_rounds
from harness.sandbox import CommandResult, Sandbox
from harness.stages.guidelines import (
    GuidelinesStage,
    extract_check_commands,
    sync_checks_yaml,
)
from harness.stages.implement import ImplementStage, diff_changed_paths, snapshot_tree
from harness.stages.review import (
    ReviewerAdapter,
    run_epic_gate_checks,
    run_objective_checks,
    run_review_gate,
)
from harness.stages.tickets import render_epic_md
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_guidelines import CHECKS_BLOCK, with_checks
from tests.fakes.fake_reviewer import review_result
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import epic_json
from tests.unit.test_cli import seed_project

FIXED = datetime(2026, 1, 1, tzinfo=UTC)

NODE_BLOCK = """```yaml
checks:
  test: [npm, test, --]
  lint: [npm, run, lint]
  types: [npx, tsc, --noEmit]
  e2e_test: [npx, playwright, test]
```"""


class RecordingSandbox(Sandbox):
    def __init__(self, root: Path) -> None:
        super().__init__(root=root)
        self.commands: list[list[str]] = []

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        self.commands.append(command)
        return CommandResult(exit_code=0, stdout="ok", stderr="")


def node_checks() -> CheckCommands:
    return extract_check_commands(f"# G\n\n{NODE_BLOCK}\n")


# -- extract_check_commands ------------------------------------------------


def test_extract_reads_the_checks_block_with_defaults_for_omitted_fields() -> None:
    checks = node_checks()
    assert checks.test == ["npm", "test", "--"]
    assert checks.format == []  # omitted -> not declared
    assert checks.test_scope_style == "append_paths"
    assert checks.e2e_test == ["npx", "playwright", "test"]


def test_extract_ignores_unrelated_yaml_blocks() -> None:
    text = "```yaml\nphases: []\n```\n\n" + CHECKS_BLOCK
    assert extract_check_commands(text).test == ["pytest"]


def test_extract_raises_when_the_block_is_missing() -> None:
    with pytest.raises(StageError, match="no fenced YAML block"):
        extract_check_commands("# Guidelines\n\nno block here")


@pytest.mark.parametrize(
    "block",
    [
        "```yaml\nchecks: [not, a, mapping]\n```",
        "```yaml\nchecks:\n  lint: [ruff]\n```",  # test is required
        "```yaml\nchecks:\n  test: []\n```",  # ...and non-empty
        "```yaml\nchecks:\n  test: [pytest]\n  test_scope_style: sometimes\n```",
        "```yaml\nchecks: {test: [pytest\n```",  # not YAML
    ],
)
def test_extract_raises_for_an_invalid_block(block: str) -> None:
    with pytest.raises(StageError):
        extract_check_commands(block)


# -- the guidelines stage --------------------------------------------------


def no_conflict() -> GenerationResult:
    return GenerationResult(
        text='{"conflict_found": false, "conflict": null, "resolution": null, '
        '"revised_concept": null}',
        usage=TokenUsage(1, 1),
    )


def gen(text: str) -> GenerationResult:
    return GenerationResult(text=text, usage=TokenUsage(1, 1))


def guidelines_folder(tmp_path: Path) -> ProjectFolder:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.spec_concept_md, "# Concept")
    folder.write_text(folder.spec_project_state_md, "# Project state")
    return folder


def test_the_stage_writes_spec_checks_yaml_from_the_block(tmp_path: Path) -> None:
    folder = guidelines_folder(tmp_path)
    adapter = FakeTextAdapter(script=[gen(f"# G\n\n{NODE_BLOCK}\n"), no_conflict()])

    result = GuidelinesStage(folder=folder, clock=FrozenClock(FIXED)).run(folder, adapter, "")

    assert folder.spec_checks_yaml in result.outputs_written
    written = yaml.safe_load(folder.spec_checks_yaml.read_text(encoding="utf-8"))
    assert written["test"] == ["npm", "test", "--"]
    assert len(adapter.calls) == 2  # no re-ask


def test_a_missing_block_is_re_asked_once_and_the_repair_is_used(tmp_path: Path) -> None:
    folder = guidelines_folder(tmp_path)
    adapter = FakeTextAdapter(
        script=[gen("# G, no block"), gen(with_checks("# G2")), no_conflict()]
    )

    GuidelinesStage(folder=folder, clock=FrozenClock(FIXED)).run(folder, adapter, "")

    assert "no fenced YAML block" in adapter.calls[1][0]
    assert folder.spec_guidelines_md.read_text(encoding="utf-8").startswith("# G2")
    assert folder.spec_checks_yaml.is_file()


def test_a_block_that_stays_invalid_after_the_re_ask_raises(tmp_path: Path) -> None:
    folder = guidelines_folder(tmp_path)
    adapter = FakeTextAdapter(script=[gen("# G"), gen("# G again"), no_conflict()])

    with pytest.raises(StageError):
        GuidelinesStage(folder=folder, clock=FrozenClock(FIXED)).run(folder, adapter, "")

    assert len(adapter.calls) == 2  # exactly one re-ask
    assert not folder.spec_checks_yaml.exists()


def test_the_guidelines_template_demands_the_checks_block() -> None:
    from harness.prompts import DEFAULT_TEMPLATE_DIR

    text = (DEFAULT_TEMPLATE_DIR / "v1" / "guidelines.md").read_text(encoding="utf-8")
    assert "checks:" in text and "test_scope_style" in text


def test_sync_rederives_checks_from_a_hand_edited_guidelines_file(tmp_path: Path) -> None:
    folder = guidelines_folder(tmp_path)
    folder.write_text(folder.spec_guidelines_md, with_checks())
    assert sync_checks_yaml(folder) is not None
    folder.write_text(folder.spec_guidelines_md, f"# edited\n\n{NODE_BLOCK}\n")

    checks = sync_checks_yaml(folder)

    assert checks is not None and checks.test == ["npm", "test", "--"]
    assert yaml.safe_load(folder.spec_checks_yaml.read_text(encoding="utf-8"))["test"] == [
        "npm",
        "test",
        "--",
    ]


def test_sync_leaves_a_pre_t700_project_alone(tmp_path: Path) -> None:
    folder = guidelines_folder(tmp_path)
    folder.write_text(folder.spec_guidelines_md, "# Guidelines without a block")
    assert sync_checks_yaml(folder) is None
    assert not folder.spec_checks_yaml.exists()


# -- freeze ----------------------------------------------------------------


def frozen_folder(tmp_path: Path, *, checks: bool) -> tuple[ProjectFolder, str]:
    folder = guidelines_folder(tmp_path)
    folder.write_text(folder.spec_guidelines_md, "# G")
    if checks:
        sync_text = with_checks()
        folder.write_text(folder.spec_guidelines_md, sync_text)
        sync_checks_yaml(folder)
    return folder, freeze_spec(folder, FrozenClock(FIXED)).version


def test_checks_are_frozen_with_the_spec_and_exposed_by_read_frozen(tmp_path: Path) -> None:
    folder, version = frozen_folder(tmp_path, checks=True)
    frozen = read_frozen(folder, version)
    assert frozen.checks is not None and frozen.checks.lint == ["ruff", "check", "."]
    assert (folder.spec_lock_dir / version / "checks.yaml").is_file()
    assert frozen.checks_hash is not None


def test_a_spec_frozen_without_checks_loads_with_none(tmp_path: Path) -> None:
    folder, version = frozen_folder(tmp_path, checks=False)
    assert read_frozen(folder, version).checks is None


def test_an_old_manifest_without_a_checks_hash_loads_with_none(tmp_path: Path) -> None:
    import json

    folder, version = frozen_folder(tmp_path, checks=False)
    manifest = folder.spec_lock_dir / version / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    del data["checks_hash"]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert read_frozen(folder, version).checks is None


# -- command construction --------------------------------------------------


def test_no_declared_checks_run_exactly_the_python_defaults(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    run_objective_checks(sandbox, ["tests/unit/test_a.py"])
    assert sandbox.commands == [
        ["pytest", "tests/unit/test_a.py"],
        ["ruff", "check", "."],
        ["ruff", "format", "--check", "."],
        ["pyright"],
    ]


def test_declared_commands_run_in_order_with_the_ticket_paths_appended(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    result = run_objective_checks(sandbox, ["tests/a.test.ts"], node_checks())
    assert sandbox.commands == [
        ["npm", "test", "--", "tests/a.test.ts"],
        ["npm", "run", "lint"],
        ["npx", "tsc", "--noEmit"],
    ]
    assert result.all_passed
    assert result.details["format"] == "(not declared)"
    assert "$ format: (not declared)" in result.output


def test_a_project_declaring_only_test_runs_only_that(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    result = run_objective_checks(sandbox, [], CheckCommands(test=["go", "test", "./..."]))
    assert sandbox.commands == [["go", "test", "./..."]]
    assert result.lint_passed and result.format_passed and result.types_passed


def test_test_scope_style_none_runs_the_test_command_as_written(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    checks = CheckCommands(test=["make", "test"], test_scope_style="none")
    run_objective_checks(sandbox, ["tests/a.py"], checks)
    assert sandbox.commands == [["make", "test"]]


def test_a_failing_declared_command_fails_its_slot(tmp_path: Path) -> None:
    class FailingLint(RecordingSandbox):
        def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
            self.commands.append(command)
            return CommandResult(
                exit_code=1 if command[:2] == ["npm", "run"] else 0, stdout="", stderr=""
            )

    result = run_objective_checks(FailingLint(tmp_path), [], node_checks())
    assert result.lint_passed is False and result.tests_passed is True


def test_the_epic_gate_uses_the_declared_e2e_command(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    run_epic_gate_checks(sandbox, "tests/e2e/E01", node_checks())
    assert sandbox.commands[0] == ["npx", "playwright", "test"]  # e2e alone, no linters
    assert sandbox.commands[1:] == [
        ["npm", "test", "--"],
        ["npm", "run", "lint"],
        ["npx", "tsc", "--noEmit"],
    ]


def test_the_epic_gate_without_e2e_test_appends_the_e2e_dir_to_test(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    checks = CheckCommands(test=["go", "test"])
    run_epic_gate_checks(sandbox, "tests/e2e/E01", checks)
    assert sandbox.commands == [["go", "test", "tests/e2e/E01"], ["go", "test"]]


def test_the_review_gate_receives_the_declared_checks_and_renders_no_changes(
    tmp_path: Path,
) -> None:
    import asyncio

    sandbox = RecordingSandbox(tmp_path)
    prompts: list[str] = []

    class Reviewer:
        def review(
            self,
            ticket: str,
            diff_paths: list[Path],
            criteria: str,
            objective_results: str,
            prompt: str,
        ) -> ReviewResult:
            prompts.append(prompt)
            return review_result(passed=True)

    asyncio.run(
        run_review_gate(
            ticket_id="T-010",
            ticket_text="# T-010",
            test_paths=["tests/a.test.ts"],
            changed_paths=[],
            sandbox=sandbox,
            adapter=Reviewer(),
            checks=node_checks(),
        )
    )

    assert sandbox.commands[0] == ["npm", "test", "--", "tests/a.test.ts"]
    assert "(no files changed)" in prompts[0] and "[src" not in prompts[0]


# -- change detection ------------------------------------------------------


def write(root: Path, relative: str, text: str = "x") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_snapshot_covers_the_whole_root_but_skips_harness_and_tool_directories(
    tmp_path: Path,
) -> None:
    kept = [
        write(tmp_path, "src/x.py"),
        write(tmp_path, "tests/test_x.py"),
        write(tmp_path, "package.json"),
        write(tmp_path, "src/build/gen.py"),  # a nested `build` package is real code
    ]
    skipped = [
        write(tmp_path, "spec/concept.md"),
        write(tmp_path, "journal/progress.json"),
        write(tmp_path, ".git/HEAD"),
        write(tmp_path, ".venv/lib/x.py"),
        write(tmp_path, "venv/lib/x.py"),
        write(tmp_path, "node_modules/pkg/index.js"),
        write(tmp_path, "src/__pycache__/x.pyc"),
        write(tmp_path, ".ruff_cache/a"),
        write(tmp_path, ".pytest_cache/a"),
        write(tmp_path, ".mypy_cache/a"),
        write(tmp_path, "dist/a.js"),
        write(tmp_path, "build/a.js"),
        write(tmp_path, "harness.config.yaml"),
    ]

    snapshot = snapshot_tree(tmp_path)

    assert set(snapshot) == set(kept)
    assert not set(snapshot) & set(skipped)


def test_the_exclude_set_is_a_parameter(tmp_path: Path) -> None:
    write(tmp_path, "docs/a.md")
    write(tmp_path, "src/x.py")
    assert set(snapshot_tree(tmp_path, exclude=frozenset({"docs"}))) == {tmp_path / "src/x.py"}


def stage_with_checks(
    tmp_path: Path, sandbox: Sandbox, reviewer: ReviewerAdapter, *, checks_block: str | None = None
) -> tuple[ImplementStage, ProjectFolder]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    folder.write_text(folder.spec_concept_md, "# Concept")
    guidelines = with_checks("# Guidelines", checks_block) if checks_block else "# Guidelines"
    folder.write_text(folder.spec_guidelines_md, guidelines)
    if checks_block:
        sync_checks_yaml(folder)
    version = freeze_spec(folder, FrozenClock(FIXED)).version
    epic = Epic.model_validate(epic_json("E01", "core"))
    folder.write_text(folder.spec_epic_md(epic.id, epic.slug), render_epic_md(epic))
    folder.write_text(
        folder.spec_tickets_dir / "010-thing.md",
        "# T-010\n\n### Epic\nE01\n\n### Tests\n- tests/test_x.py\n\n"
        "## Connections\n- depends on:\n",
    )
    stage = ImplementStage(
        epics_acceptance_tests=False,
        folder=folder,
        frozen_version=version,
        clock=FrozenClock(FIXED),
        sandbox=sandbox,
        reviewer=reviewer,
    )
    return stage, folder


class CapturingReviewer:
    def __init__(self) -> None:
        self.diff_paths: dict[str, list[Path]] = {}

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        self.diff_paths.setdefault(ticket, diff_paths)  # the first round's
        return review_result(passed=True)


def test_the_implement_stage_runs_the_frozen_declared_commands(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    stage, folder = stage_with_checks(
        tmp_path, sandbox, CapturingReviewer(), checks_block=NODE_BLOCK
    )
    agent = FakeCodingAgent([ScriptedRun(agent_ok("done")), ScriptedRun(agent_ok("ok"))])

    stage.run(folder, agent, "")

    assert ["npm", "test", "--", "tests/test_x.py"] in sandbox.commands
    assert ["npm", "run", "lint"] in sandbox.commands
    assert not any(c[0] in {"pytest", "ruff", "pyright"} for c in sandbox.commands)
    assert ["npm", "test", "--"] in sandbox.commands  # the final full-suite regression net


def test_a_pre_t700_freeze_keeps_the_python_defaults(tmp_path: Path) -> None:
    sandbox = RecordingSandbox(tmp_path)
    stage, folder = stage_with_checks(tmp_path, sandbox, CapturingReviewer())
    agent = FakeCodingAgent([ScriptedRun(agent_ok("done")), ScriptedRun(agent_ok("ok"))])

    stage.run(folder, agent, "")

    assert ["pytest", "tests/test_x.py"] in sandbox.commands
    assert ["ruff", "check", "."] in sandbox.commands


def test_tests_and_sources_both_reach_the_reviewer_but_journal_and_spec_writes_do_not(
    tmp_path: Path,
) -> None:
    reviewer = CapturingReviewer()
    stage, folder = stage_with_checks(tmp_path, RecordingSandbox(tmp_path), reviewer)
    agent = FakeCodingAgent(
        [
            ScriptedRun(
                agent_ok("done"),
                writes={
                    "src/x.py": "x = 1\n",
                    "tests/test_x.py": "def test_x(): ...\n",
                    "journal/notes.md": "private",
                    "spec/extra.md": "private",
                },
            ),
            ScriptedRun(agent_ok("ok")),
        ]
    )

    stage.run(folder, agent, "")

    seen = {p.relative_to(tmp_path).as_posix() for p in reviewer.diff_paths["T-010"]}
    assert {"src/x.py", "tests/test_x.py"} <= seen
    assert not any(p.startswith(("journal/", "spec/")) for p in seen)
    # and those writes are undone and held against the round (PBH-54)
    assert not (tmp_path / "spec" / "extra.md").exists()
    first = read_rounds(folder, "T-010")[0]
    assert [f.id for f in first.findings.findings] == ["F-OBJ-H1"]


def test_a_round_that_changes_nothing_reports_an_empty_changed_set(tmp_path: Path) -> None:
    reviewer = CapturingReviewer()
    stage, folder = stage_with_checks(tmp_path, RecordingSandbox(tmp_path), reviewer)
    agent = FakeCodingAgent([ScriptedRun(agent_ok("nothing to do")), ScriptedRun(agent_ok("ok"))])

    stage.run(folder, agent, "")

    assert reviewer.diff_paths["T-010"] == []


def test_diff_changed_paths_still_reports_new_and_modified_files(tmp_path: Path) -> None:
    before = snapshot_tree(tmp_path)
    created = write(tmp_path, "tests/test_new.py")
    assert diff_changed_paths(before, snapshot_tree(tmp_path)) == [created]


# -- status ----------------------------------------------------------------


def test_status_shows_the_declared_commands_on_one_line(tmp_path: Path) -> None:
    folder = seed_project(tmp_path)
    folder.write_text(folder.spec_checks_yaml, yaml.safe_dump(node_checks().model_dump()))

    result = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Checks: test=npm test --; lint=npm run lint; types=npx tsc --noEmit" in result.stdout


def test_status_says_when_no_checks_are_declared(tmp_path: Path) -> None:
    seed_project(tmp_path)
    result = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Checks: (none declared — the Python defaults run)" in result.stdout
