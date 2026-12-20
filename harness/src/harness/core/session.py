"""The parallel session the current thread works for (PBH-10) — stamped onto
run-log entries so concurrent calls can be told apart. `None` outside a
parallel session."""

from contextvars import ContextVar

current_session: ContextVar[str | None] = ContextVar("harness_session", default=None)
