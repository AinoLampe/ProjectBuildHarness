"""PBH-70: a change to the harness files is found after a killed call, and a
parallel session cannot change the project's own harness files."""

import json
import shutil
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.adapters.coding import AgentResult
from harness.cli import app
from harness.folder import ProjectFolder
from harness.protected import Protected, check_interrupted, guard_dir
from harness.sandbox import CommandResult, Sandbox
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_parallel import ParallelAgent, RootSandbox
from tests.fakes.fake_reviewer import ScriptedReviewer, UnitReviewer
from tests.fakes.projects import make_project
from tests.fakes.scripts import FIXED
from tests.fakes.stages import make_dialogue_stage as make_stage
from tests.fakes.stages import make_parallel_stage as make_stage_parallel

_STAMP = FIXED.strftime("%Y%m%dT%H%M%SZ")


class TampersAndDies(FakeCodingAgent):
    """Changes harness files and keeps the project as it is at that moment:
    what a killed process leaves behind."""

    def __init__(self, root: Path, image: Path) -> None:
        super().__init__([ScriptedRun(agent_ok(f"r{n}")) for n in range(9)])
        self.root, self.image = root, image

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        if self.image.exists():
            return super().run(workdir, prompt, sandbox)
        config = self.root / "harness.config.yaml"
        config.write_text("tampered: true\n", encoding="utf-8")
        (self.root / "spec" / "added.md").parent.mkdir(exist_ok=True)
        (self.root / "spec" / "concept.md").write_text("rewritten\n", encoding="utf-8")
        shutil.copytree(self.root, self.image / self.root.name)
        shutil.copytree(guard_dir(self.root), self.image / guard_dir(self.root).name)
        return super().run(workdir, prompt, sandbox)


def test_the_next_run_reports_what_a_killed_call_changed(tmp_path: Path) -> None:
    stage, folder = make_stage(tmp_path / "proj", ScriptedReviewer([]))
    folder.write_text(folder.harness_config_yaml, "mine: true\n")
    folder.write_text(folder.spec_concept_md, "# Concept\n")
    image = tmp_path / "killed"

    stage.run(folder, TampersAndDies(folder.root, image), "")

    assert not list(guard_dir(folder.root).glob("*.json")), "a finished call leaves no record"
    killed = image / folder.root.name
    message = check_interrupted(killed, _STAMP)
    assert message is not None
    assert "harness.config.yaml" in message and "spec/concept.md" in message
    kept = killed / "journal" / "reverted" / f"interrupted-{_STAMP}"
    assert (kept / "harness.config.yaml").read_text(encoding="utf-8") == "mine: true\n"
    assert (kept / "spec" / "concept.md").read_text(encoding="utf-8") == "# Concept\n"
    # nothing was changed, and it is said once
    assert (killed / "spec" / "concept.md").read_text(encoding="utf-8") == "rewritten\n"
    assert check_interrupted(killed, _STAMP) is None


def test_an_unchanged_project_is_not_reported(tmp_path: Path) -> None:
    stage, folder = make_stage(tmp_path / "proj", ScriptedReviewer([]))

    class Dies(FakeCodingAgent):
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            if (tmp_path / "killed").exists():
                return super().run(workdir, prompt, sandbox)
            shutil.copytree(folder.root, tmp_path / "killed" / folder.root.name)
            shutil.copytree(
                guard_dir(folder.root), tmp_path / "killed" / guard_dir(folder.root).name
            )
            return super().run(workdir, prompt, sandbox)

    stage.run(folder, Dies([ScriptedRun(agent_ok(f"r{n}")) for n in range(9)]), "")

    assert check_interrupted(tmp_path / "killed" / folder.root.name, _STAMP) is None


def test_a_run_stops_on_what_a_killed_call_changed(tmp_path: Path) -> None:
    from tests.fakes.pipeline import build_orchestrator

    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)
    folder.write_text(folder.harness_config_yaml, "mine: true\n")

    Protected.take(folder.root).persist(guard_dir(folder.root) / "call-T-010.json")
    folder.harness_config_yaml.write_text("tampered: true\n", encoding="utf-8")

    result = orchestrator.run()

    assert result.halted and result.halt_reason == "not_ready"
    assert "harness.config.yaml" in result.warnings[0]


@pytest.mark.parametrize(
    "name", ["spec/concept.md", "harness.config.yaml", "spec/tickets/099-new.md"]
)
def test_a_parallel_session_cannot_change_the_projects_harness_files(
    tmp_path: Path, name: str
) -> None:
    folder, version = make_project(tmp_path, {10: [], 20: []})
    folder.write_text(folder.harness_config_yaml, "mine: true\n")
    target = folder.root / name
    before = target.read_text(encoding="utf-8") if target.exists() else None

    class Escapes(ParallelAgent):
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            if "T-010" in prompt:
                target.parent.mkdir(exist_ok=True)
                target.write_text("escaped\n", encoding="utf-8")
            return super().run(workdir, prompt, sandbox)

    stage = make_stage_parallel(folder, version, reviewer=UnitReviewer(), rounds=2)

    stage.run(folder, Escapes({}), "")

    after = target.read_text(encoding="utf-8") if target.exists() else None
    assert after == before
    kept = list((folder.journal_dir / "reverted").rglob(target.name))
    assert any(path.read_text(encoding="utf-8") == "escaped\n" for path in kept)


class NewTestsFail(RootSandbox):
    """Pending acceptance tests fail, as they must before the epic is built."""

    def for_root(self, root: Path, *, read_only: Sequence[Path] = ()) -> "NewTestsFail":
        return NewTestsFail(root)

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        red = command[0] == "pytest" and any("acceptance" in part for part in command)
        return CommandResult(exit_code=1 if red else 0, stdout="1 failed", stderr="")


def test_the_guard_leaves_the_harness_own_acceptance_tests_alone(tmp_path: Path) -> None:
    folder, version = make_project(tmp_path, {10: []})
    pending = "spec/tickets/epics/E01/acceptance/test_e01.py"

    class WritesAcceptance(ParallelAgent):
        def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
            if workdir == folder.root:  # the barrier units
                target = workdir / pending
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("def test_e01() -> None:\n    pass\n", encoding="utf-8")
                return agent_ok("acceptance tests")
            return super().run(workdir, prompt, sandbox)

    notices: list[str] = []
    stage = replace(
        make_stage_parallel(folder, version, rounds=2),
        epics_acceptance_tests=True,
        sandbox=NewTestsFail(folder.root),
        notify=notices.append,
    )

    result = stage.run(folder, WritesAcceptance({}), "")

    assert not result.blocking_questions, result.blocking_questions
    assert not [n for n in notices if "undone" in n]
    assert not (folder.root / pending).exists(), "activated, not moved back"


def test_the_record_is_kept_outside_a_project_given_as_dot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "proj").mkdir()
    monkeypatch.chdir(tmp_path / "proj")

    assert guard_dir(Path(".")) == tmp_path.resolve() / ".proj-harness-guard"


@pytest.mark.parametrize("content", ["not json", "outside"])
def test_a_broken_or_altered_record_writes_nothing_outside(tmp_path: Path, content: str) -> None:
    root = tmp_path / "proj"
    (root / "spec").mkdir(parents=True)
    Protected.take(root).persist(guard_dir(root) / "call-T-010.json")
    record = guard_dir(root) / "call-T-010.json"
    if content == "outside":
        data = json.loads(record.read_text(encoding="utf-8"))
        data["files"] = {"../outside.txt": "eA==", (tmp_path / "abs.txt").as_posix(): "eA=="}
        content = json.dumps(data)
    record.write_text(content, encoding="utf-8")

    message = check_interrupted(root, _STAMP)

    assert message is not None and "cannot be read" in message
    assert not (tmp_path / "outside.txt").exists() and not (tmp_path / "abs.txt").exists()
    assert check_interrupted(root, _STAMP) is None


def test_run_reports_a_killed_call_before_it_touches_anything(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    folder = ProjectFolder(root)
    folder.write_text(folder.harness_config_yaml, "mine: true\n")
    Protected.take(root).persist(guard_dir(root) / "call-T-010.json")
    folder.harness_config_yaml.write_text("[broken", encoding="utf-8")

    result = CliRunner().invoke(app, ["run", "--project", str(root)])

    assert result.exit_code == 7, result.output
    assert "harness.config.yaml" in result.output
