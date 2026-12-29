"""Reading and replacing files another thread or process may have open.

Windows refuses to replace a file while somebody reads it, and to open one that
is just being replaced: the UI reads the journal while a run writes it. Both
last moments only, so the call is tried again for a short while.
"""

import os
import time
from collections.abc import Callable
from pathlib import Path

_WAIT_S = 2.0
_PAUSE_S = 0.01


def _retried[T](call: Callable[[], T]) -> T:
    deadline = time.monotonic() + _WAIT_S
    while True:
        try:
            return call()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(_PAUSE_S)


def replace(source: Path, target: Path) -> None:
    """`os.replace`, waiting for a reader of `target` to close it."""
    _retried(lambda: os.replace(source, target))


def read_text(path: Path) -> str:
    """The UTF-8 text of `path`, waiting for a replacement of it to finish."""
    return _retried(lambda: path.read_text(encoding="utf-8"))
