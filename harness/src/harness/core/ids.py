"""Identifiers the harness numbers itself."""


def format_increment_id(number: int) -> str:
    """`inc-0001`, `inc-0002`, ... (T-620)."""
    return f"inc-{number:04d}"
