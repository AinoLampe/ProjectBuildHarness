"""PBH-70: a change to the harness files is found after a killed call, and a
parallel session cannot change the project's own harness files."""

import shutil
from pathlib import Path

import pytest

from harness.adapters.coding import AgentResult
from harness.protected import check_interrupted, guard_dir
from harness.sandbox import Sandbox
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_parallel import ParallelAgent, UnitReviewer
from tests.unit.test_parallel import make_project
from tests.unit.test_parallel import make_stage as make_stage_parallel
from tests.unit.test_review_dialogue import FIXED, ScriptedReviewer, make_stage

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
    from tests.test_e2e_pipeline import build_orchestrator

    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)
    folder.write_text(folder.harness_config_yaml, "mine: true\n")
    from harness.protected import Protected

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
