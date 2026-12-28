"""The real worker process with a scripted model and agent (PBH-31): no
network, no Docker. `python -m tests.fakes.fake_worker --project X`.

`FAKE_WORKER` selects what happens: `hang-model` blocks in a command during the
first model call, `escalate` makes the reviewer reject for ever, `interview`
makes the concept stage ask a question, `parallel` and `hang-parallel` build
two tickets in parallel sessions (the second kind blocks in each).
"""

import os
import sys
from pathlib import Path
from typing import cast

from harness import cli, worker
from harness.adapters.coding import AgentResult
from harness.adapters.text import GenerationResult
from harness.config import HarnessConfig
from harness.core.clock import Clock
from harness.folder import ProjectFolder
from harness.freeze import latest_version
from harness.orchestrator import Orchestrator, OrchestratorResult
from harness.processes import run_process
from harness.sandbox import Sandbox
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_interview import WITH_BLOCKING_JSON
from tests.fakes.fake_parallel import ParallelAgent, UnitReviewer
from tests.test_e2e_pipeline import build_orchestrator, text_script
from tests.unit.test_parallel import make_stage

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
        make_stage(self.folder, version).run(self.folder, agent, rendered_prompt="")
        return OrchestratorResult(["implement"], halted=False, halt_reason=None)


def _build(folder: ProjectFolder, config: HarnessConfig, clock: Clock) -> Orchestrator:
    del config, clock
    mode = os.environ.get("FAKE_WORKER", "")
    if mode.endswith("parallel"):
        return cast("Orchestrator", ParallelBuild(folder, hang=mode == "hang-parallel"))
    config_text = folder.harness_config_yaml.read_text(encoding="utf-8")
    script = text_script()
    if mode == "interview":
        first = script[0]
        assert isinstance(first, GenerationResult)
        script[0:1] = [GenerationResult(WITH_BLOCKING_JSON, first.usage), first]
    if mode == "twice":  # a second concept, after a rejection
        script[0:0] = text_script()[:4]
    requirements = folder.requirements_md.read_text(encoding="utf-8")
    orchestrator, _folder, text, _coding = build_orchestrator(
        folder.root, config_text=config_text, text_script_override=script
    )
    folder.requirements_md.write_text(requirements, encoding="utf-8")
    if mode == "escalate":
        orchestrator.reviewer_adapter = UnitReviewer({"T-010"})
        orchestrator.coding_adapter = FakeCodingAgent(
            [ScriptedRun(result=agent_ok("tried")) for _ in range(20)]
        )
    if mode == "hang-model":
        generate = text.generate

        def hang(prompt: str, files: dict[str, str], **kwargs: str) -> GenerationResult:
            pid_file = folder.root.parent / "sleeper.pid"
            run_process([sys.executable, "-c", SLEEPER, str(pid_file)], timeout=600)
            return generate(prompt, files, **kwargs)

        text.generate = hang  # type: ignore[method-assign]
    return orchestrator


def main() -> None:
    cli.build_orchestrator = _build
    cli.preflight_sandbox = lambda folder, config: None
    worker.main(sys.argv[1:])


if __name__ == "__main__":
    main()
