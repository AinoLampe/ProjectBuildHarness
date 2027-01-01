"""Names the harness builds: tried in turn until one is free, and the ids of
units."""

from collections.abc import Iterator
from itertools import count


def numbered(name: str) -> Iterator[str]:
    """`name`, then `name-2`, `name-3` and so on, without end."""
    yield name
    for number in count(2):
        yield f"{name}-{number}"


# how the answer the harness gives a merge resolver's escalation itself begins
SUPERSEDED = "superseded"
_MERGE = "::merge"


def merge_unit_id(ticket_id: str) -> str:
    """The unit that resolves the merge of a ticket."""
    return f"{ticket_id}{_MERGE}"


def is_merge_unit(unit_id: str) -> bool:
    return unit_id.endswith(_MERGE)


def ticket_of_unit(unit_id: str) -> str:
    """The ticket a merge unit belongs to; any other unit id as it is."""
    return unit_id.removesuffix(_MERGE)
