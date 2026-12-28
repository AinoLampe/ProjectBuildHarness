"""Takes credentials out of texts that are shown in the page (PBH-28)."""

import os
import re
from collections.abc import Mapping

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.IGNORECASE)
# shorter values are settings, not credentials, and would blank out ordinary words
_SHORTEST = 8
_REMOVED = "[removed]"
_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?<=Bearer )[A-Za-z0-9._~+/=-]{8,}"),
    # a token or a password in an address
    re.compile(r"(?<=://)[^/\s@]+(?=@)"),
)


def redact(text: str, environ: Mapping[str, str] | None = None) -> str:
    """`text` without the values of credential variables and what looks like one."""
    for name, value in (os.environ if environ is None else environ).items():
        if len(value) >= _SHORTEST and _SECRET_NAME.search(name):
            text = text.replace(value, _REMOVED)
    for pattern in _PATTERNS:
        text = pattern.sub(_REMOVED, text)
    return text
