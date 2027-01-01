"""Texts and scripted answers that several tests share (PBH-96)."""

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime

from harness.adapters.claude_code import ReviewResult
from harness.adapters.text import GenerationResult, TokenUsage
from harness.contracts import (
    RequirementItem,
)
from harness.folder import ProjectFolder
from tests.fakes.fake_coding import FakeCodingAgent, ScriptedRun, agent_ok
from tests.fakes.fake_guidelines import with_checks
from tests.fakes.fake_interview import (
    ALL_READY_JSON,
    NO_BLOCKING_JSON,
    questions_json,
)
from tests.fakes.fake_reviewer import ledger, review_result
from tests.fakes.fake_tickets import (
    epic_json,
    plan_result,
    single_epic_script,
    ticket_json,
    tickets_result,
)

FIXED = datetime(2026, 1, 1, tzinfo=UTC)


NO_BLOCKING = NO_BLOCKING_JSON


READY_CONCEPT = """# Concept

## Components
Auth service, API gateway.

## Data Model
User, Project.

## External Interfaces
REST API.

## Technology Stack
Python, Postgres.

## Data and Control Flows
Request flows through the gateway.

## Phasing
No phasing is needed for this project.
"""


PHASED_CONCEPT = READY_CONCEPT.replace(
    "No phasing is needed for this project.",
    "```yaml\nphases:\n  - id: phase-1\n    name: MVP\n    scope: core\n    active: true\n"
    "  - id: phase-2\n    name: Later\n    scope: rest\n    active: false\n"
    "stop_after_active_phase: true\n```",
)


GUIDELINES_TEXT = with_checks("# Guidelines\n\nTest-first, typed, small modules.")


CONSOLIDATION_NO_CONFLICT = (
    '{"conflict_found": false, "conflict": null, "resolution": null, "revised_concept": null}'
)


def text_script(concept_text: str = READY_CONCEPT) -> list[GenerationResult | Exception]:
    return [
        GenerationResult(text=NO_BLOCKING, usage=TokenUsage(10, 10)),  # brainstorm
        GenerationResult(text=concept_text, usage=TokenUsage(10, 10)),  # concept write
        GenerationResult(text=NO_BLOCKING, usage=TokenUsage(10, 10)),  # self-review
        GenerationResult(text=ALL_READY_JSON, usage=TokenUsage(10, 10)),  # readiness
        GenerationResult(text=GUIDELINES_TEXT, usage=TokenUsage(10, 10)),  # guidelines
        GenerationResult(text=CONSOLIDATION_NO_CONFLICT, usage=TokenUsage(10, 10)),
        *single_epic_script(),  # epic plan + one epic's tickets
    ]


def coding_script() -> list[ScriptedRun | Exception]:
    return [
        ScriptedRun(result=agent_ok("implemented")),
        ScriptedRun(result=agent_ok("matches requirements")),
    ]


UNITS = {"T-010", "T-020", "E01::close", "__final_acceptance__"}


def two_ticket_script() -> list[GenerationResult | Exception]:
    return [
        *text_script()[:-2],
        plan_result(epic_json()),
        tickets_result(ticket_json("010", "alpha"), ticket_json("020", "beta")),
    ]


def clean_files() -> dict[tuple[str, str], list[dict[str, str]]]:
    return {
        ("implement", "T-010"): [{"src/alpha.py": "ALPHA = 1\n"}],
        ("implement", "T-020"): [{"src/beta.py": "BETA = 2\n"}],
    }


NO_BLOCKING_QUESTIONS = questions_json(
    assumptions=(("A-1", "low", "Single relational DB."),),
    suggestions=(("S-1", "low", "Add caching."),),
)


READY_CONCEPT_WITH_PHASING = """# Concept

## Components
Auth service, API gateway.

## Data Model
User, Project entities.

## External Interfaces
REST API.

## Technology Stack
Python, Postgres.

## Data and Control Flows
Request flows through the gateway.

## Phasing
```yaml
phases:
  - id: phase-1
    name: MVP
    scope: core
    active: true
stop_after_active_phase: true
```
"""


PENDING_E01 = "spec/tickets/epics/E01/acceptance"


PENDING_E02 = "spec/tickets/epics/E02/acceptance"


TEST_E01 = f"{PENDING_E01}/test_e01_scenarios.py"


TEST_E02 = f"{PENDING_E02}/test_e02_scenarios.py"


def run_of(summary: str, **writes: str) -> ScriptedRun:
    return ScriptedRun(agent_ok(summary), writes=dict(writes))


def two_epic_script() -> list[ScriptedRun | Exception]:
    return [
        run_of("e01 tests", **{TEST_E01: "def test_e01():\n    raise AssertionError\n"}),
        run_of("t010"),
        run_of("t020"),
        run_of("e02 tests", **{TEST_E02: "def test_e02():\n    raise AssertionError\n"}),
        run_of("t030"),
    ]


CONFLICT_FILES = {
    ("implement", "T-010"): [{"src/shared.py": "VALUE = 'from ten'\n"}],
    ("implement", "T-020"): [{"src/shared.py": "VALUE = 'from twenty'\n"}],
}


def once_merged(folder: ProjectFolder, path: str) -> Callable[[], bool]:
    """True when `path` has reached the integration branch (the project root)."""
    return lambda: (folder.root / path).exists()


def shared_first(folder: ProjectFolder) -> dict[str, Callable[[], bool]]:
    """T-010 merges first, T-020 then conflicts."""
    return {"T-020": once_merged(folder, "src/shared.py")}


def item(
    item_id: str, text: str, source: str, priority: str = "must", kind: str = "functional"
) -> RequirementItem:
    return RequirementItem.model_validate(
        {"id": item_id, "kind": kind, "text": text, "source": source, "priority": priority}
    )


def normalised_json(
    items: list[RequirementItem], *, ambiguities: Sequence[Mapping[str, object]] | None = None
) -> str:
    return json.dumps(
        {
            "title": "My project",
            "summary": "A small service.",
            "requirements": [i.model_dump(mode="json") for i in items],
            "ambiguities": ambiguities or [],
        }
    )


OK = review_result(passed=True)


def result_of(
    *findings_: object, verdict: str | None = None, round_number: int = 1
) -> ReviewResult:
    from harness.contracts import Finding

    items = [f for f in findings_ if isinstance(f, Finding)]
    return ReviewResult(
        findings=ledger(*items, verdict=verdict, round_number=round_number),
        usage=TokenUsage(0, 0),
    )


def coding(*first: ScriptedRun) -> FakeCodingAgent:
    # the scripted rounds for T-010, then plenty of valid runs for T-020
    return FakeCodingAgent([*first, *[ScriptedRun(agent_ok("later")) for _ in range(6)]])
