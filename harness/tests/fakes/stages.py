"""Builders for the stages under test (PBH-96). `build_implement_stage` is the
one place that calls `ImplementStage`; the others set what their tests share."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from harness.budget import BudgetGuard
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.sandbox import Sandbox
from harness.stages.concept import ConceptStage
from harness.stages.implement import ImplementStage
from harness.stages.review import ReviewerAdapter
from tests.fakes.fake_inspector import FakeInspector
from tests.fakes.fake_parallel import RootSandbox
from tests.fakes.fake_reviewer import FakeReviewerAdapter, ScriptedReviewer, UnitReviewer
from tests.fakes.projects import setup_project
from tests.fakes.sandbox import ScriptedSandbox
from tests.fakes.scripts import FIXED


def build_implement_stage(
    folder: ProjectFolder,
    version: str,
    *,
    sandbox: Sandbox,
    reviewer: ReviewerAdapter,
    max_review_rounds: int = 3,
    epics_acceptance_tests: bool = False,
    **settings: Any,
) -> ImplementStage:
    return ImplementStage(
        folder=folder,
        frozen_version=version,
        clock=FrozenClock(FIXED),
        sandbox=sandbox,
        reviewer=reviewer,
        max_review_rounds=max_review_rounds,
        epics_acceptance_tests=epics_acceptance_tests,
        **settings,
    )


def make_stage(
    folder: ProjectFolder, version: str, *, max_review_rounds: int = 3
) -> ImplementStage:
    return build_implement_stage(
        folder,
        version,
        sandbox=ScriptedSandbox(folder.root),
        reviewer=FakeReviewerAdapter(verdicts=[]),
        max_review_rounds=max_review_rounds,
    )


def make_dialogue_stage(
    tmp_path: Path,
    reviewer: ScriptedReviewer,
    *,
    max_rounds: int = 3,
    red_pytest_runs: int = 0,
    inspector: FakeInspector | None = None,
) -> tuple[ImplementStage, ProjectFolder]:
    folder, version = setup_project(tmp_path)
    stage = build_implement_stage(
        folder,
        version,
        sandbox=ScriptedSandbox(folder.root, red_pytest_runs=red_pytest_runs),
        reviewer=reviewer,
        max_review_rounds=max_rounds,
        proposals_inspector=inspector,
    )
    return stage, folder


def make_stage_from(
    folder: ProjectFolder, reviewer: ScriptedReviewer, like: ImplementStage
) -> tuple[ImplementStage, ProjectFolder]:
    stage = build_implement_stage(
        folder,
        like.frozen_version,
        sandbox=ScriptedSandbox(folder.root),
        reviewer=reviewer,
        max_review_rounds=like.max_review_rounds,
    )
    return stage, folder


def make_epic_stage(
    folder: ProjectFolder,
    version: str,
    sandbox: ScriptedSandbox,
    reviewer: UnitReviewer,
    *,
    acceptance: bool = True,
    max_rounds: int = 3,
) -> ImplementStage:
    return build_implement_stage(
        folder,
        version,
        sandbox=sandbox,
        reviewer=reviewer,
        max_review_rounds=max_rounds,
        epics_acceptance_tests=acceptance,
    )


def make_parallel_stage(
    folder: ProjectFolder,
    version: str,
    *,
    reviewer: UnitReviewer | None = None,
    max_sessions: int = 2,
    red: Callable[[Path], bool] | None = None,
    budget: BudgetGuard | None = None,
    reserve: float = 0.0,
    rounds: int = 1,
) -> ImplementStage:
    return build_implement_stage(
        folder,
        version,
        sandbox=RootSandbox(folder.root, red),
        reviewer=reviewer or UnitReviewer(),
        max_review_rounds=rounds,
        parallel_implementation_enabled=True,
        max_parallel_sessions=max_sessions,
        budget=budget,
        session_reserve_usd=reserve,
    )


def make_concept_stage(folder: ProjectFolder, ask: object, **kwargs: object) -> ConceptStage:
    return ConceptStage(
        folder=folder,
        max_rounds=3,
        ask_user=ask,  # type: ignore[arg-type]
        phasing_policy="concept_decides",
        clock=FrozenClock(FIXED),
        **kwargs,  # type: ignore[arg-type]
    )
