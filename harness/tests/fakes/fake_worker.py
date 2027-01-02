"""The real worker process with a scripted model and agent (PBH-31): no
network, no Docker. `python -m tests.fakes.fake_worker --project X`.

`FAKE_WORKER` selects what happens: `hang-model` blocks in a command during the
first model call, `escalate` makes the reviewer reject for ever, `interview`
makes the concept stage ask a question (`survey`: with proposed answers),
`twice` has a second concept for a
rejected one, `unusable` asks a question and, while the file `unusable-once` is
beside the project, gives an unreadable answer after it, `usage` reaches a usage
limit, `full` asks with proposed answers and at every gate and can be resumed,
`parallel` and `hang-parallel` build
two tickets in parallel sessions (the second kind blocks in each).
"""

import os
import sys
from pathlib import Path
from typing import cast

from harness import setup_run, worker
from harness.adapters.claude_cli import UsageLimitReached
from harness.adapters.coding import AgentResult
from harness.adapters.text import GenerationResult, TokenUsage
from harness.config import HarnessConfig
from harness.core.clock import Clock
from harness.folder import ProjectFolder
from harness.freeze import latest_version
from harness.interview_progress import load_progress
from harness.orchestrator import Orchestrator, OrchestratorResult
from harness.processes import run_process
from harness.sandbox import Sandbox
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_interview import SURVEY_JSON, WITH_BLOCKING_JSON
from tests.fakes.fake_parallel import ParallelAgent
from tests.fakes.fake_reviewer import UnitReviewer
from tests.fakes.pipeline import build_orchestrator
from tests.fakes.scripts import text_script
from tests.fakes.stages import make_parallel_stage as make_stage

# a command that would outlive the worker if nobody ended it; it says who it is
SLEEPER = (
    "import os,sys,time,pathlib;"
    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()));"
    "time.sleep(300)"
)


class HangingAgent(ParallelAgent):
    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        ticket = "T-010" if "T-010" in prompt else "T-020"
        pid_file = self.pids / f"sleeper-{ticket}.pid"
        run_process([sys.executable, "-c", SLEEPER, str(pid_file)], timeout=600)
        return super().run(workdir, prompt, sandbox)

    pids: Path


class ParallelBuild:
    """Stands in for the orchestrator: only the parallel implementation."""

    def __init__(self, folder: ProjectFolder, *, hang: bool) -> None:
        self.folder = folder
        self.hang = hang

    def run(self) -> OrchestratorResult:
        files = {("implement", f"T-0{n}0"): [{f"src/f{n}.py": "X = 1\n"}] for n in (1, 2)}
        agent = HangingAgent(files) if self.hang else ParallelAgent(files)
        if isinstance(agent, HangingAgent):
            agent.pids = self.folder.root.parent
        version = latest_version(self.folder)
        assert version is not None
        make_stage(self.folder, version).run(self.folder, agent)
        return OrchestratorResult(["implement"], halted=False, halt_reason=None)


class StuckAgent(FakeCodingAgent):
    """Does not come back, once: `marker` is removed when it starts."""

    def __init__(self, marker: Path) -> None:
        super().__init__([])
        self.marker = marker

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        self.marker.unlink()
        pid_file = self.marker.parent / "sleeper.pid"
        run_process([sys.executable, "-c", SLEEPER, str(pid_file)], timeout=600)
        raise AssertionError("not reached")


def _left_to_do(
    folder: ProjectFolder, script: list[GenerationResult | Exception], asked: str
) -> list[GenerationResult | Exception]:
    """The script without the answers an earlier run has used: the calls a
    resumed interview replays, and the stages whose results are there."""
    brainstorm = [GenerationResult(asked, TokenUsage(10, 10)), *script[:4]]
    guidelines, tickets = script[4:6], script[6:]
    saved = load_progress(folder.read_text(folder.spec_interview_json, required=False))
    if folder.spec_concept_md.is_file():
        brainstorm = []
    elif saved is not None:
        brainstorm = brainstorm[sum(1 for step in saved.steps if step.kind == "model") :]
    if folder.spec_guidelines_md.is_file():
        guidelines = []
    if (folder.spec_tickets_dir / "000-overview.md").is_file():
        tickets = []
    return [*brainstorm, *guidelines, *tickets]


def _unreadable_once(
    folder: ProjectFolder, script: list[GenerationResult | Exception], asked: str
) -> None:
    """While `unusable-once` is beside the project, the first answer after the
    question cannot be read, also when asked a second time."""
    once = folder.root.parent / "unusable-once"
    if not once.is_file():
        return
    once.unlink()
    first = script[0]
    at = 1 if isinstance(first, GenerationResult) and first.text == asked else 0
    junk = GenerationResult("I cannot say.", TokenUsage(10, 10))
    script[at:at] = [junk, junk]


def _build(folder: ProjectFolder, config: HarnessConfig, clock: Clock) -> Orchestrator:  # noqa: C901 - one branch per fake mode
    del config, clock
    mode = os.environ.get("FAKE_WORKER", "")
    if mode.endswith("parallel"):
        return cast("Orchestrator", ParallelBuild(folder, hang=mode == "hang-parallel"))
    config_text = folder.harness_config_yaml.read_text(encoding="utf-8")
    script = text_script()
    if mode in ("interview", "survey"):
        first = script[0]
        assert isinstance(first, GenerationResult)
        asked = SURVEY_JSON if mode == "survey" else WITH_BLOCKING_JSON
        script[0:1] = [GenerationResult(asked, first.usage), first]
    if mode == "twice":  # a second concept, after a rejection
        script[0:0] = text_script()[:4]
    if mode == "full":  # every gate asks; a resumed run skips what is done
        config_text = CONFIG_YAML.replace(": auto_approve", ": interactive")
        script = _left_to_do(folder, script, SURVEY_JSON)
        _unreadable_once(folder, script, SURVEY_JSON)
    if mode == "unusable":
        script = _left_to_do(folder, script, WITH_BLOCKING_JSON)
        _unreadable_once(folder, script, WITH_BLOCKING_JSON)
    requirements = folder.requirements_md.read_text(encoding="utf-8")
    orchestrator, _folder, text, _coding = build_orchestrator(
        folder.root, config_text=config_text, text_script_override=script
    )
    folder.requirements_md.write_text(requirements, encoding="utf-8")
    if mode == "escalate":
        orchestrator.reviewer_adapter = UnitReviewer(failing={"T-010"})
        orchestrator.coding_adapter = FakeCodingAgent(
            [ScriptedRun(result=agent_ok("tried")) for _ in range(20)]
        )
    if mode == "ask":  # the implementer asks two questions, once
        question = {
            "question": "Which store?",
            "options": [
                {"text": "SQLite", "consequence": "one file", "recommended": False},
                {"text": "Postgres", "consequence": "a server", "recommended": True},
            ],
        }
        orchestrator.coding_adapter = FakeCodingAgent(
            [
                ScriptedRun(result=agent_ok("asking", open_questions=[question, "Which port?"])),
                *[ScriptedRun(result=agent_ok("done")) for _ in range(20)],
            ]
        )
    if mode == "usage":

        def limited(prompt: str, files: dict[str, str], **kwargs: str) -> GenerationResult:
            raise UsageLimitReached("limit reached", kind="usage", resets_at="17:00")

        text.generate = limited  # type: ignore[method-assign]
    hang_once = folder.root.parent / "hang-implement"
    if mode == "full" and hang_once.is_file():
        orchestrator.coding_adapter = StuckAgent(hang_once)
    if mode == "hang-model":
        generate = text.generate

        def hang(prompt: str, files: dict[str, str], **kwargs: str) -> GenerationResult:
            pid_file = folder.root.parent / "sleeper.pid"
            run_process([sys.executable, "-c", SLEEPER, str(pid_file)], timeout=600)
            return generate(prompt, files, **kwargs)

        text.generate = hang  # type: ignore[method-assign]
    return orchestrator


def main() -> None:
    setup_run.build_orchestrator = _build
    # neither Docker nor the `claude` CLI is there on every machine that tests
    setup_run.preflight_backend = lambda config, environ=None: None
    setup_run.preflight_effort = lambda folder, config: None
    setup_run.preflight_sandbox = lambda folder, config: None
    worker.main(sys.argv[1:])


if __name__ == "__main__":
    main()
