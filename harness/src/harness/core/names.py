"""Names that are tried in turn until one is free."""

from collections.abc import Iterator
from itertools import count


def numbered(name: str) -> Iterator[str]:
    """`name`, then `name-2`, `name-3` and so on, without end."""
    yield name
    for number in count(2):
        yield f"{name}-{number}"
