"""Ticket dependency graph: cycle detection + deterministic topological sort
(concept §9.1, §10.2). Pure logic over structured ticket records — `blocks`
and `depends_on` both contribute ordering edges (`blocks` is just the inverse
declaration of `depends_on`); `relates_to` is non-blocking and ignored for
ordering."""

import heapq
import re
from dataclasses import dataclass, field

from harness.core.errors import DagCycleError, DagReferenceError

_ID_PREFIX_RE = re.compile(r"^T-", re.IGNORECASE)
_ID_NUMBER_RE = re.compile(r"^(\d{3})")
_EPIC_SECTION_RE = re.compile(r"###\s*Epic\s*\n\s*(E\d{2})\b", re.IGNORECASE)


def normalise_ticket_id(raw: str) -> str:
    """Canonicalise a ticket-id reference to its bare 3-digit form: `T-010`,
    `010`, and `010-some-slug` all normalise to `010` (T-360) — so the
    modules that parse Connections (`tickets.py`, `build_plan.py`) agree on
    one id shape regardless of how a model spells the reference."""
    stripped = _ID_PREFIX_RE.sub("", raw.strip())
    match = _ID_NUMBER_RE.match(stripped)
    if match is None:
        raise DagReferenceError(f"cannot parse a ticket id from {raw!r}")
    return match.group(1)


@dataclass(frozen=True)
class TicketNode:
    id: str
    depends_on: list[str] = field(default_factory=list[str])
    blocks: list[str] = field(default_factory=list[str])
    relates_to: list[str] = field(default_factory=list[str])


def ticket_epic_id(text: str) -> str | None:
    """The epic a ticket's `### Epic` section names, or None without one."""
    match = _EPIC_SECTION_RE.search(text)
    return match.group(1).upper() if match else None


def check_references(nodes: list[TicketNode], known: set[str], detail: str) -> None:
    """`DagReferenceError` for the first `depends on` / `blocks` id that is not
    in `known`; `detail` ends the message."""
    for node in nodes:
        for ref in (*node.depends_on, *node.blocks):
            if ref not in known:
                raise DagReferenceError(
                    f"ticket {node.id!r} references unknown ticket id {ref!r}{detail}"
                )


def edges_within(nodes: list[TicketNode], members: set[str]) -> list[TicketNode]:
    """`nodes` with only the edges that lead to one of `members`."""
    return [
        TicketNode(
            id=node.id,
            depends_on=[d for d in node.depends_on if d in members],
            blocks=[b for b in node.blocks if b in members],
        )
        for node in nodes
    ]


def topological_order(nodes: list[TicketNode]) -> list[str]:
    """A stable, deterministic build order in which every dependency
    precedes its dependent. Raises `DagCycleError` naming the cycle if the
    graph is cyclic, or `DagReferenceError` if a node references an id not
    present among `nodes` (T-360) — never a bare `KeyError`."""
    prerequisites, successors = _edges(nodes)
    in_degree = {node_id: len(before) for node_id, before in prerequisites.items()}

    ready = [node_id for node_id, degree in in_degree.items() if degree == 0]
    heapq.heapify(ready)
    order: list[str] = []

    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for successor in sorted(successors[current]):
            in_degree[successor] -= 1
            if in_degree[successor] == 0:
                heapq.heappush(ready, successor)

    if len(order) != len(in_degree):
        remaining = sorted(set(in_degree) - set(order))
        raise DagCycleError(f"ticket dependency graph has a cycle among: {remaining}")

    return order


def topological_order_grouped(
    groups: dict[str, list[TicketNode]], group_deps: dict[str, list[str]]
) -> list[tuple[str, list[str]]]:
    """Group order (a topological order over the groups' own dependency
    graph), then node order within each group (T-640). A node may only be
    ordered by edges inside its own group here; cross-group edges are the
    caller's closure rule. `DagCycleError`/`DagReferenceError` at either
    level."""
    group_nodes = [
        TicketNode(id=group_id, depends_on=list(group_deps.get(group_id, [])))
        for group_id in groups
    ]
    for group_id in group_deps:
        if group_id not in groups:
            raise DagReferenceError(f"group_deps names unknown group {group_id!r}")
    ordered: list[tuple[str, list[str]]] = []
    for group_id in topological_order(group_nodes):
        members = groups[group_id]
        local = edges_within(members, {node.id for node in members})
        ordered.append((group_id, topological_order(local)))
    return ordered


def _edges(nodes: list[TicketNode]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(prerequisites, successors) per id, after reference validation. `blocks`
    is folded into the inverse `depends_on` edge."""
    all_ids = {node.id for node in nodes}
    check_references(nodes, all_ids, " in its Connections (depends on / blocks)")
    prerequisites: dict[str, set[str]] = {node_id: set() for node_id in all_ids}
    successors: dict[str, set[str]] = {node_id: set() for node_id in all_ids}
    for node in nodes:
        for prerequisite in node.depends_on:
            prerequisites[node.id].add(prerequisite)
            successors[prerequisite].add(node.id)
        for dependent in node.blocks:
            prerequisites[dependent].add(node.id)
            successors[node.id].add(dependent)
    return prerequisites, successors


def parallel_batches(nodes: list[TicketNode]) -> list[list[str]]:
    """Level-based ("wave") schedule (PBH-5): batch 0 holds every ticket with
    no prerequisites, batch N every ticket whose prerequisites all sit in
    earlier batches — so each batch can run concurrently. Ids inside a batch
    are sorted, the same tie-break as `topological_order`, hence flattening
    the batches is a valid topological order. Raises `DagCycleError` /
    `DagReferenceError` exactly like `topological_order`."""
    prerequisites, _successors = _edges(nodes)
    remaining = set(prerequisites)
    done: set[str] = set()
    batches: list[list[str]] = []
    while remaining:
        batch = sorted(i for i in remaining if prerequisites[i] <= done)
        if not batch:
            raise DagCycleError(f"ticket dependency graph has a cycle among: {sorted(remaining)}")
        batches.append(batch)
        done.update(batch)
        remaining.difference_update(batch)
    return batches


def ready_nodes(
    nodes: list[TicketNode], done: set[str], *, excluded: set[str] | None = None
) -> list[str]:
    """The incremental scheduler query (PBH-5): ids not yet `done` (nor in
    `excluded`, e.g. started or failed) whose prerequisites are all in
    `done`, sorted. `done` ids unknown to the graph raise
    `DagReferenceError`."""
    prerequisites, _successors = _edges(nodes)
    unknown = sorted(done - set(prerequisites))
    if unknown:
        raise DagReferenceError(f"done set names unknown ticket ids: {unknown}")
    skip = done | (excluded or set())
    return sorted(i for i, deps in prerequisites.items() if i not in skip and deps <= done)


def transitive_dependents(nodes: list[TicketNode], root: str) -> set[str]:
    """Every id that (transitively) depends on `root` — what an escalated or
    failed unit blocks (PBH-8). `root` itself is not included."""
    _prerequisites, successors = _edges(nodes)
    if root not in successors:
        raise DagReferenceError(f"unknown ticket id {root!r}")
    seen: set[str] = set()
    stack = [root]
    while stack:
        for successor in successors[stack.pop()]:
            if successor not in seen:
                seen.add(successor)
                stack.append(successor)
    return seen


def parallel_batches_grouped(
    groups: dict[str, list[TicketNode]], group_deps: dict[str, list[str]]
) -> list[tuple[str, list[list[str]]]]:
    """Epic-aware batches (PBH-5): groups (epics) in the topological order of
    `topological_order_grouped`, each with its own waves. Epics never overlap
    in this version — every epic's batches finish before the next epic starts —
    and edges between groups are the caller's closure rule, as there."""
    result: list[tuple[str, list[list[str]]]] = []
    for group_id, _ordered in topological_order_grouped(groups, group_deps):
        members = groups[group_id]
        local = edges_within(members, {node.id for node in members})
        result.append((group_id, parallel_batches(local)))
    return result
