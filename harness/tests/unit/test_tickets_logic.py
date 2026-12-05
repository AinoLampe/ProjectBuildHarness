"""Test-first: pure validation, ordering and rendering logic for Stage 2
(T-190, reworked for epics in T-640)."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from harness.contracts import EpicPlan, TicketItem, TicketSet, parse_structured
from harness.core.errors import DagCycleError, DagReferenceError, EpicClosureError, StageError
from harness.stages.implement import parse_epic_file, parse_ticket_file, plan_build_order
from harness.stages.tickets import (
    check_epic_closure,
    filter_active_phase,
    render_epic_md,
    render_overview_md,
    render_ticket_md,
    validate_build_order,
    validate_epic_plan,
    validate_epic_tickets,
)
from tests.fakes.fake_tickets import epic_json, ticket_json


def item(
    ticket_id: str,
    slug: str = "x",
    epic: str = "E01",
    *,
    depends_on: list[str] | None = None,
    blocks: list[str] | None = None,
    phase: str | None = None,
    tests: list[str] | None = None,
) -> TicketItem:
    return TicketItem.model_validate(
        ticket_json(
            ticket_id, slug, epic, depends_on=depends_on, blocks=blocks, phase=phase, tests=tests
        )
    )


def plan(*epics: dict[str, object]) -> EpicPlan:
    return EpicPlan.model_validate({"overview_md": "Overview.", "epics": list(epics)})


# --- contracts -------------------------------------------------------------------------


def test_ticket_without_tests_or_epic_fails_contract_validation() -> None:
    no_tests = ticket_json("010", "a", tests=[])
    with pytest.raises(ValidationError):
        TicketItem.model_validate(no_tests)
    no_epic = {k: v for k, v in ticket_json("010", "a").items() if k != "epic"}
    with pytest.raises(ValidationError):
        TicketItem.model_validate(no_epic)


def test_ticket_and_epic_ids_are_shape_checked() -> None:
    with pytest.raises(ValidationError):
        TicketItem.model_validate(ticket_json("10", "a"))
    with pytest.raises(ValidationError):
        plan(epic_json("epic-1"))


def test_connections_are_normalised_and_overview_references_dropped() -> None:
    t = item("020", depends_on=["T-010", "010-scaffold", "000"], blocks=["030"])
    assert t.connections.depends_on == ["010", "010"]
    assert t.connections.blocks == ["030"]


def test_unparseable_connection_is_a_validation_error_not_a_crash() -> None:
    with pytest.raises(ValidationError):
        TicketItem.model_validate(ticket_json("010", "a", depends_on=["banana"]))


def test_an_epic_plan_needs_an_epic_with_a_scenario_and_unique_ids() -> None:
    with pytest.raises(ValidationError):
        EpicPlan.model_validate({"overview_md": "x", "epics": []})
    no_scenarios = epic_json("E01")
    no_scenarios["acceptance_scenarios"] = []
    with pytest.raises(ValidationError):
        plan(no_scenarios)
    with pytest.raises(ValidationError):
        plan(epic_json("E01"), epic_json("E01", "other"))


def test_ticket_set_parses_from_json_text() -> None:
    text = '{"tickets": [' + json.dumps(ticket_json("010", "core")) + "]}"
    assert parse_structured(text, TicketSet).tickets[0].tests == ["tests/unit/test_core.py"]


# --- epic graph, closure, ordering ------------------------------------------------------


def test_epic_order_is_topological() -> None:
    p = plan(epic_json("E02", "b", ["E01"]), epic_json("E01", "a"))
    assert validate_epic_plan(p) == ["E01", "E02"]


def test_cyclic_epics_raise_dag_cycle_error() -> None:
    p = plan(epic_json("E01", "a", ["E02"]), epic_json("E02", "b", ["E01"]))
    with pytest.raises(DagCycleError):
        validate_epic_plan(p)


def test_unknown_epic_dependency_raises_reference_error() -> None:
    with pytest.raises(DagReferenceError):
        validate_epic_plan(plan(epic_json("E01", "a", ["E09"])))


def test_closure_violation_names_both_tickets_and_both_epics() -> None:
    p = plan(epic_json("E01", "a"), epic_json("E02", "b"))  # E02 does not depend on E01
    tickets = [item("010", "a", "E01"), item("020", "b", "E02", depends_on=["010"])]
    with pytest.raises(EpicClosureError) as caught:
        check_epic_closure(p, tickets)
    message = str(caught.value)
    assert all(token in message for token in ("020", "010", "E01", "E02"))


def test_closure_also_applies_to_blocks_edges() -> None:
    p = plan(epic_json("E01", "a"), epic_json("E02", "b"))
    tickets = [item("010", "a", "E01", blocks=["020"]), item("020", "b", "E02")]
    with pytest.raises(EpicClosureError):
        check_epic_closure(p, tickets)


def test_cross_epic_dependency_is_allowed_when_the_epic_declares_it() -> None:
    p = plan(epic_json("E01", "a"), epic_json("E02", "b", ["E01"]))
    check_epic_closure(p, [item("010", "a", "E01"), item("020", "b", "E02", depends_on=["010"])])


def test_unknown_ticket_reference_raises_reference_error() -> None:
    p = plan(epic_json("E01", "a"))
    with pytest.raises(DagReferenceError, match="999"):
        check_epic_closure(p, [item("010", "a", depends_on=["999"])])


def test_epic_batch_validation_flags_wrong_epic_empty_batch_and_duplicate_ids() -> None:
    p = plan(epic_json("E01", "a"), epic_json("E02", "b", ["E01"]))
    e01, e02 = p.epics
    with pytest.raises(StageError, match="E01"):
        validate_epic_tickets(e02, [item("020", "b", "E01")], set())
    with pytest.raises(StageError, match="at least one"):
        validate_epic_tickets(e01, [], set())
    with pytest.raises(StageError, match="duplicate"):
        validate_epic_tickets(e02, [item("010", "b", "E02")], {"010"})


def test_validate_build_order_orders_dependencies_and_detects_cycles() -> None:
    ok = [item("010", "a", blocks=["020"]), item("020", "b")]
    order, dropped = validate_build_order(ok, ok)
    assert order == ["010", "020"] and dropped == []
    cyclic = [item("010", "a", depends_on=["020"]), item("020", "b", depends_on=["010"])]
    with pytest.raises(DagCycleError):
        validate_build_order(cyclic, cyclic)


def test_validate_build_order_drops_cross_phase_dependency_without_erroring() -> None:
    active = item("010", "active", phase="phase-1", depends_on=["020"])
    deferred = item("020", "deferred", phase="phase-2")
    order, dropped = validate_build_order([active, deferred], [active])
    assert order == ["010"]
    assert dropped == ["010 -> 020"]


def test_filter_active_phase_keeps_matching_and_untagged_tickets() -> None:
    tickets = [item("010", "a", phase="phase-1"), item("020", "b", phase="phase-2"), item("030")]
    assert [t.id for t in filter_active_phase(tickets, "phase-1")] == ["010", "030"]
    assert len(filter_active_phase(tickets, None)) == 3


# --- rendering round trips (structure -> markdown -> Stage 3 parsers) -------------------


def test_ticket_rendering_round_trips_through_parse_ticket_file() -> None:
    t = item(
        "020", "core", "E02", depends_on=["010"], blocks=["030"], tests=["tests/a.py", "tests/b"]
    )
    spec = parse_ticket_file(Path("020-core.md"), render_ticket_md(t))
    assert spec.id == "T-020"
    assert spec.epic == "E02"
    assert spec.depends_on == ["T-010"] and spec.blocks == ["T-030"]
    assert spec.test_paths == ["tests/a.py", "tests/b"]


def test_ticket_without_an_epic_section_fails_loudly() -> None:
    with pytest.raises(StageError, match="Epic"):
        parse_ticket_file(Path("010-a.md"), "### Goal\nx\n\n### Connections\n- depends on:\n")


def test_epic_rendering_round_trips_through_parse_epic_file() -> None:
    p = plan(epic_json("E01", "a"), epic_json("E02", "b", ["E01"], ["Given x When y Then z", "S2"]))
    epic = p.epics[1]
    spec = parse_epic_file(Path("E02-b.md"), render_epic_md(epic, ["020", "030"]))
    assert spec.id == "E02"
    assert spec.depends_on_epics == ["E01"]
    assert spec.ticket_ids == ["T-020", "T-030"]
    assert spec.scenarios == ["Given x When y Then z", "S2"]


def test_overview_lists_epic_order_and_tickets_per_epic() -> None:
    p = plan(epic_json("E02", "b", ["E01"]), epic_json("E01", "a"))
    text = render_overview_md(p, ["E01", "E02"], {"E01": ["010", "020"], "E02": ["030"]})
    assert text.startswith("Overview.")
    assert "Build order: E01 -> E02" in text
    assert "tickets: 010, 020" in text and "tickets: 030" in text


def test_plan_build_order_is_epics_then_tickets_with_free_edges_inside_an_epic() -> None:
    p = plan(epic_json("E02", "b", ["E01"]), epic_json("E01", "a"))
    tickets = [
        item("010", "a", "E01", blocks=["020"]),
        item("020", "a2", "E01"),
        item("030", "b", "E02", depends_on=["020"]),
    ]
    specs = [parse_ticket_file(Path(f"{t.id}-{t.slug}.md"), render_ticket_md(t)) for t in tickets]
    epics = [parse_epic_file(Path(f"{e.id}-{e.slug}.md"), render_epic_md(e)) for e in p.epics]
    assert plan_build_order(specs, epics) == [("E01", ["T-010", "T-020"]), ("E02", ["T-030"])]


def test_plan_build_order_rejects_a_ticket_whose_epic_file_is_missing() -> None:
    t = item("010", "a", "E05")
    spec = parse_ticket_file(Path("010-a.md"), render_ticket_md(t))
    with pytest.raises(StageError, match="E05"):
        plan_build_order([spec], [])
