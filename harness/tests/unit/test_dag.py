"""Behavioural tests for the ticket DAG (T-080, T-360)."""

import pytest

from harness.core.errors import DagCycleError, DagReferenceError
from harness.dag import (
    TicketNode,
    check_references,
    edges_within,
    normalise_ticket_id,
    parallel_batches,
    parallel_batches_grouped,
    ready_nodes,
    ticket_epic_id,
    topological_order,
    topological_order_grouped,
    transitive_dependents,
)


def test_empty_dag_yields_empty_order() -> None:
    assert topological_order([]) == []


def test_single_node_with_no_edges() -> None:
    assert topological_order([TicketNode(id="T-010")]) == ["T-010"]


def test_depends_on_precedes_its_dependent() -> None:
    nodes = [
        TicketNode(id="T-020", depends_on=["T-010"]),
        TicketNode(id="T-010"),
    ]
    order = topological_order(nodes)
    assert order.index("T-010") < order.index("T-020")


def test_blocks_is_equivalent_to_the_inverse_depends_on() -> None:
    nodes = [
        TicketNode(id="T-010", blocks=["T-020"]),
        TicketNode(id="T-020"),
    ]
    order = topological_order(nodes)
    assert order.index("T-010") < order.index("T-020")


def test_diamond_dependency_graph_respects_all_edges() -> None:
    # T-010 -> {T-020, T-030} -> T-040
    nodes = [
        TicketNode(id="T-010"),
        TicketNode(id="T-020", depends_on=["T-010"]),
        TicketNode(id="T-030", depends_on=["T-010"]),
        TicketNode(id="T-040", depends_on=["T-020", "T-030"]),
    ]
    order = topological_order(nodes)
    assert order.index("T-010") < order.index("T-020")
    assert order.index("T-010") < order.index("T-030")
    assert order.index("T-020") < order.index("T-040")
    assert order.index("T-030") < order.index("T-040")


def test_relates_to_is_non_blocking_and_ignored_for_ordering() -> None:
    nodes = [
        TicketNode(id="T-020", relates_to=["T-099"]),
        TicketNode(id="T-099"),
    ]
    # T-099 is never declared as a dependency or blocker — no ordering constraint,
    # and it must not raise even though T-020 "relates to" an otherwise-unconnected node.
    order = topological_order(nodes)
    assert set(order) == {"T-020", "T-099"}


def test_cyclic_graph_raises_dag_cycle_error_naming_the_cycle() -> None:
    nodes = [
        TicketNode(id="T-010", depends_on=["T-020"]),
        TicketNode(id="T-020", depends_on=["T-010"]),
    ]
    with pytest.raises(DagCycleError) as exc_info:
        topological_order(nodes)
    message = str(exc_info.value)
    assert "T-010" in message
    assert "T-020" in message


def test_self_dependency_is_a_cycle() -> None:
    nodes = [TicketNode(id="T-010", depends_on=["T-010"])]
    with pytest.raises(DagCycleError):
        topological_order(nodes)


def test_ordering_is_deterministic_across_repeated_calls() -> None:
    nodes = [
        TicketNode(id="T-030"),
        TicketNode(id="T-010"),
        TicketNode(id="T-020"),
    ]
    first = topological_order(nodes)
    second = topological_order(list(reversed(nodes)))
    assert first == second == ["T-010", "T-020", "T-030"]


def test_unknown_depends_on_reference_raises_typed_error_naming_both_ids() -> None:
    nodes = [TicketNode(id="T-020", depends_on=["T-010"])]
    with pytest.raises(DagReferenceError) as exc_info:
        topological_order(nodes)
    message = str(exc_info.value)
    assert "T-020" in message
    assert "T-010" in message


def test_unknown_blocks_reference_raises_typed_error() -> None:
    nodes = [TicketNode(id="T-010", blocks=["T-999"])]
    with pytest.raises(DagReferenceError, match="T-999"):
        topological_order(nodes)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("010", "010"),
        ("T-010", "010"),
        ("t-010", "010"),
        ("010-core-primitives", "010"),
        ("T-010-core-primitives", "010"),
        (" T-010 ", "010"),
        ("000", "000"),
    ],
)
def test_normalise_ticket_id_handles_every_spelling(raw: str, expected: str) -> None:
    assert normalise_ticket_id(raw) == expected


def test_normalise_ticket_id_rejects_unparseable_input() -> None:
    with pytest.raises(DagReferenceError):
        normalise_ticket_id("not-a-ticket-id")


def test_topological_order_grouped_orders_groups_then_nodes() -> None:
    groups = {
        "E02": [TicketNode(id="T-030", depends_on=["T-020"])],
        "E01": [TicketNode(id="T-020"), TicketNode(id="T-010", blocks=["T-020"])],
    }
    assert topological_order_grouped(groups, {"E02": ["E01"]}) == [
        ("E01", ["T-010", "T-020"]),
        ("E02", ["T-030"]),
    ]


def test_topological_order_grouped_raises_at_either_level() -> None:
    with pytest.raises(DagCycleError):
        topological_order_grouped({"A": [], "B": []}, {"A": ["B"], "B": ["A"]})
    with pytest.raises(DagReferenceError):
        topological_order_grouped({"A": []}, {"A": ["Z"]})
    with pytest.raises(DagCycleError):
        topological_order_grouped(
            {"A": [TicketNode(id="1", depends_on=["2"]), TicketNode(id="2", depends_on=["1"])]}, {}
        )


# ---- PBH-5: parallel batches / ready set ---------------------------------


def _n(id_: str, deps: list[str] | None = None, blocks: list[str] | None = None) -> TicketNode:
    return TicketNode(id=id_, depends_on=deps or [], blocks=blocks or [])


def test_batches_chain_is_one_ticket_per_batch() -> None:
    nodes = [_n("003", ["002"]), _n("002", ["001"]), _n("001")]
    assert parallel_batches(nodes) == [["001"], ["002"], ["003"]]


def test_batches_diamond_runs_the_middle_in_parallel() -> None:
    nodes = [_n("001"), _n("002", ["001"]), _n("003", ["001"]), _n("004", ["002", "003"])]
    assert parallel_batches(nodes) == [["001"], ["002", "003"], ["004"]]


def test_batches_independent_tickets_are_one_sorted_batch() -> None:
    assert parallel_batches([_n("003"), _n("001"), _n("002")]) == [["001", "002", "003"]]


def test_batches_blocks_edge_counts_like_depends_on() -> None:
    nodes = [_n("001", blocks=["002"]), _n("002")]
    assert parallel_batches(nodes) == [["001"], ["002"]]


def test_batches_flatten_to_a_valid_topological_order() -> None:
    nodes = [
        _n("005", ["003", "004"]),
        _n("004", ["001"]),
        _n("003", ["002"]),
        _n("002"),
        _n("001"),
    ]
    flat = [i for batch in parallel_batches(nodes) for i in batch]
    position = {i: k for k, i in enumerate(flat)}
    assert sorted(flat) == ["001", "002", "003", "004", "005"]
    for node in nodes:
        for dep in node.depends_on:
            assert position[dep] < position[node.id]


def test_batches_empty_graph() -> None:
    assert parallel_batches([]) == []


def test_batches_cycle_raises() -> None:
    with pytest.raises(DagCycleError):
        parallel_batches([_n("001", ["002"]), _n("002", ["001"])])


def test_batches_unknown_reference_raises() -> None:
    with pytest.raises(DagReferenceError):
        parallel_batches([_n("001", ["999"])])


def test_ready_nodes_follow_the_done_set() -> None:
    nodes = [_n("001"), _n("002", ["001"]), _n("003", ["001"]), _n("004", ["002", "003"])]
    assert ready_nodes(nodes, set()) == ["001"]
    assert ready_nodes(nodes, {"001"}) == ["002", "003"]
    assert ready_nodes(nodes, {"001", "002"}) == ["003"]
    assert ready_nodes(nodes, {"001", "002", "003"}) == ["004"]
    assert ready_nodes(nodes, {"001", "002", "003", "004"}) == []


def test_ready_nodes_excludes_running_units() -> None:
    nodes = [_n("001"), _n("002")]
    assert ready_nodes(nodes, set(), excluded={"001"}) == ["002"]


def test_ready_nodes_rejects_unknown_done_ids() -> None:
    with pytest.raises(DagReferenceError):
        ready_nodes([_n("001")], {"zzz"})


def test_transitive_dependents() -> None:
    nodes = [_n("001"), _n("002", ["001"]), _n("003", ["002"]), _n("004")]
    assert transitive_dependents(nodes, "001") == {"002", "003"}
    assert transitive_dependents(nodes, "004") == set()
    with pytest.raises(DagReferenceError):
        transitive_dependents(nodes, "nope")


def test_grouped_batches_respect_epic_order_and_ignore_cross_epic_edges() -> None:
    groups = {
        "E01": [_n("001"), _n("002"), _n("003", ["001", "002"])],
        "E02": [_n("010", ["001"]), _n("011")],
    }
    result = parallel_batches_grouped(groups, {"E02": ["E01"]})
    assert result == [
        ("E01", [["001", "002"], ["003"]]),
        ("E02", [["010", "011"]]),
    ]


def test_grouped_batches_multiple_independent_epics_are_deterministic() -> None:
    groups = {"E02": [_n("020")], "E01": [_n("010")]}
    assert [g for g, _ in parallel_batches_grouped(groups, {})] == ["E01", "E02"]


def test_grouped_batches_epic_cycle_raises() -> None:
    groups = {"E01": [_n("001")], "E02": [_n("002")]}
    with pytest.raises(DagCycleError):
        parallel_batches_grouped(groups, {"E01": ["E02"], "E02": ["E01"]})


def test_ticket_epic_id_reads_the_epic_section() -> None:
    assert ticket_epic_id("### Epic\ne02\n") == "E02"
    assert ticket_epic_id("### Goal\nE02\n") is None
    assert ticket_epic_id("### Epic\nE012\n") is None


def test_edges_within_drops_edges_to_other_nodes() -> None:
    node = TicketNode(id="001", depends_on=["002", "009"], blocks=["009", "003"])
    assert edges_within([node], {"001", "002", "003"}) == [
        TicketNode(id="001", depends_on=["002"], blocks=["003"])
    ]


def test_check_references_names_the_first_unknown_id() -> None:
    node = TicketNode(id="001", depends_on=["001"], blocks=["009"])
    with pytest.raises(DagReferenceError) as caught:
        check_references([node], {"001"}, " — detail")
    assert str(caught.value) == "ticket '001' references unknown ticket id '009' — detail"
