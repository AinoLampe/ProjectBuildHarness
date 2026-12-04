"""Scripted Stage 2 responses (T-640): the epic plan plus one ticket batch
per epic, as the fake text adapter returns them."""

import json

from harness.adapters.text import GenerationResult, TokenUsage


def epic_json(
    epic_id: str = "E01",
    slug: str = "core",
    depends_on: list[str] | None = None,
    scenarios: list[str] | None = None,
    requirement_ids: list[str] | None = None,
) -> dict[str, object]:
    return {
        "requirement_ids": ["R-001"] if requirement_ids is None else requirement_ids,
        "id": epic_id,
        "slug": slug,
        "goal": f"Deliver {slug}.",
        "capability": f"The {slug} capability.",
        "acceptance_scenarios": scenarios or ["Given a user When they act Then it works"],
        "depends_on_epics": depends_on or [],
        "definition_of_done": "All tickets done and the epic scenarios pass.",
    }


def ticket_json(
    ticket_id: str,
    slug: str,
    epic: str = "E01",
    *,
    depends_on: list[str] | None = None,
    blocks: list[str] | None = None,
    phase: str | None = None,
    tests: list[str] | None = None,
) -> dict[str, object]:
    return {
        "id": ticket_id,
        "slug": slug,
        "body": f"### Goal\nImplement {slug}.\n\n### Acceptance criteria\n- it works",
        "epic": epic,
        "tests": tests if tests is not None else [f"tests/unit/test_{slug}.py"],
        "phase": phase,
        "connections": {
            "depends_on": depends_on or [],
            "blocks": blocks or [],
            "relates_to": [],
        },
    }


def plan_result(*epics: dict[str, object], overview: str = "Overview prose.") -> GenerationResult:
    return GenerationResult(
        text=json.dumps({"overview_md": overview, "epics": list(epics)}), usage=TokenUsage(10, 10)
    )


def tickets_result(*tickets: dict[str, object]) -> GenerationResult:
    return GenerationResult(text=json.dumps({"tickets": list(tickets)}), usage=TokenUsage(10, 10))


def single_epic_script() -> list[GenerationResult]:
    """One epic with one ticket (`010-thing`): Stage 2 makes two calls."""
    return [plan_result(epic_json()), tickets_result(ticket_json("010", "thing"))]
