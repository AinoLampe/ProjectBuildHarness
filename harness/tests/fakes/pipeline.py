"""Builders for a whole `Orchestrator` with fakes (PBH-96)."""

from pathlib import Path

from harness.adapters.text import GenerationResult, TokenUsage
from harness.budget import BudgetGuard
from harness.config import load_config
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest, GateIO, GateResponse
from harness.orchestrator import Orchestrator
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_interview import ALL_READY_JSON, auto_answers
from tests.fakes.fake_parallel import ParallelAgent, RootSandbox
from tests.fakes.fake_reviewer import AlwaysPassReviewer
from tests.fakes.fake_text import FakeTextAdapter
from tests.fakes.fake_tickets import single_epic_script
from tests.fakes.sandbox import ScriptedSandbox
from tests.fakes.scripts import (
    CONSOLIDATION_NO_CONFLICT,
    FIXED,
    GUIDELINES_TEXT,
    NO_BLOCKING,
    READY_CONCEPT,
    coding_script,
    text_script,
    two_ticket_script,
)


def build_orchestrator(
    tmp_path: Path,
    *,
    config_text: str = CONFIG_YAML,
    concept_text: str = READY_CONCEPT,
    max_usd_per_run: float | None = None,
    gate_io: GateIO | None = None,
    text_script_override: list[GenerationResult | Exception] | None = None,
) -> tuple[Orchestrator, ProjectFolder, FakeTextAdapter, FakeCodingAgent]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build an authenticated project API")
    config_path = tmp_path / "harness.config.yaml"
    config_path.write_text(config_text, encoding="utf-8")
    config = load_config(config_path)

    text_adapter = FakeTextAdapter(script=text_script_override or text_script(concept_text))
    coding_agent = FakeCodingAgent(script=coding_script())
    budget = BudgetGuard(
        max_usd_per_run=max_usd_per_run or config.budget.max_usd_per_run,
        warn_at_usd=config.budget.warn_at_usd,
        enforce=not config.subscription_mode,
    )

    def default_io(_request: ApprovalRequest) -> GateResponse:
        return GateResponse(decision="approve")

    io = gate_io if gate_io is not None else default_io

    orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text_adapter,
        guidelines_adapter=text_adapter,
        tickets_adapter=text_adapter,
        coding_adapter=coding_agent,
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=ScriptedSandbox(root=tmp_path),
        gate_io=io,
        ask_user=auto_answers,
        budget_guard=budget,
    )
    return orchestrator, folder, text_adapter, coding_agent


def build(
    tmp_path: Path, config_text: str, agent: ParallelAgent
) -> tuple[Orchestrator, ProjectFolder]:
    project = tmp_path / "project"
    folder = ProjectFolder(project)
    folder.write_text(folder.requirements_md, "build an authenticated project API")
    (project / "harness.config.yaml").write_text(config_text, encoding="utf-8")
    config = load_config(project / "harness.config.yaml")
    text = FakeTextAdapter(script=two_ticket_script())
    orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text,
        guidelines_adapter=text,
        tickets_adapter=text,
        coding_adapter=agent,
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=RootSandbox(project),
        gate_io=lambda artifact: GateResponse(decision="approve"),
        ask_user=auto_answers,
        budget_guard=BudgetGuard(max_usd_per_run=1000, warn_at_usd=900),
    )
    return orchestrator, folder


def setup_orchestrator(
    tmp_path: Path, *, config_text: str = CONFIG_YAML, concept_text: str = READY_CONCEPT
) -> tuple[Orchestrator, ProjectFolder, FakeTextAdapter, FakeCodingAgent]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "build a thing")
    config_path = tmp_path / "harness.config.yaml"
    config_path.write_text(config_text, encoding="utf-8")
    config = load_config(config_path)

    text_adapter = FakeTextAdapter(
        script=[
            GenerationResult(text=NO_BLOCKING, usage=TokenUsage(10, 10)),  # brainstorm
            GenerationResult(text=concept_text, usage=TokenUsage(10, 10)),  # concept write
            GenerationResult(text=NO_BLOCKING, usage=TokenUsage(10, 10)),  # self-review
            GenerationResult(text=ALL_READY_JSON, usage=TokenUsage(10, 10)),  # readiness
            GenerationResult(text=GUIDELINES_TEXT, usage=TokenUsage(10, 10)),  # guidelines
            GenerationResult(
                text=CONSOLIDATION_NO_CONFLICT, usage=TokenUsage(10, 10)
            ),  # consolidation
            *single_epic_script(),  # epic plan + one epic's tickets
        ]
    )
    coding_agent = FakeCodingAgent(
        script=[
            ScriptedRun(result=agent_ok("implemented")),
            ScriptedRun(result=agent_ok("no drift")),
        ]
    )
    sandbox = ScriptedSandbox(root=tmp_path)
    orchestrator = Orchestrator(
        folder=folder,
        config=config,
        clock=FrozenClock(FIXED),
        concept_adapter=text_adapter,
        guidelines_adapter=text_adapter,
        tickets_adapter=text_adapter,
        coding_adapter=coding_agent,
        reviewer_adapter=AlwaysPassReviewer(),
        sandbox=sandbox,
        gate_io=lambda artifact: GateResponse(decision="approve"),
        ask_user=auto_answers,
        budget_guard=BudgetGuard(
            max_usd_per_run=config.budget.max_usd_per_run, warn_at_usd=config.budget.warn_at_usd
        ),
    )
    return orchestrator, folder, text_adapter, coding_agent
