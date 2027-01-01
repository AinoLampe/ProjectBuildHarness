"""Pure cost accounting and budget guard (concept §14). No IO, no clock, no
logging — the orchestrator routes warn/halt events to the journal.

Default prices come from `models_catalog`, which records when they were last
checked; `budget.model_rates` overrides them.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass

from harness.core.errors import BudgetExceeded, ConfigError
from harness.models_catalog import MODELS


@dataclass(frozen=True)
class ModelRate:
    """USD cost per million input/output tokens."""

    input_per_mtok_usd: float
    output_per_mtok_usd: float


RATE_TABLE: dict[str, ModelRate] = {
    model.id: ModelRate(model.input_per_mtok_usd, model.output_per_mtok_usd) for model in MODELS
}


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    rate_table: dict[str, ModelRate] | None = None,
) -> float:
    table = rate_table if rate_table is not None else RATE_TABLE
    rate = table.get(model)
    if rate is None:
        raise ConfigError(f"no rate-table entry for model {model!r}; cannot estimate cost")
    return (input_tokens / 1_000_000) * rate.input_per_mtok_usd + (
        output_tokens / 1_000_000
    ) * rate.output_per_mtok_usd


def estimate_tokens_from_text(text: str) -> int:
    """A conservative, documented placeholder token-count estimate (~4
    characters per token) used only for the *pre-call* headroom check
    (T-370) — never for post-call accounting, which always uses the
    provider's actual reported usage."""
    return max(1, len(text) // 4)


@dataclass(frozen=True)
class UsageResult:
    """Outcome of recording one call's usage against the guard."""

    cost_usd: float
    total_spent_usd: float
    warned: bool


class BudgetGuard:
    """Tracks cumulative spend across a run; warns once at `warn_at_usd`;
    raises `BudgetExceeded` pre-emptively when the *next* call would breach
    `max_usd_per_run`. A call that was made is always counted, also when it
    turned out to exceed the cap; after that no call is allowed (PBH-51).

    `rate_table` overrides/extends the module-default `RATE_TABLE` — a
    project can configure rates for models not shipped by default, or
    override the placeholder defaults (concept §1: verify pricing at run
    time).

    `enforce=False` is the subscription mode (PBH-3): a subscription is not
    billed per token, so nothing is ever refused, reserved or warned about —
    the guard only accumulates the tokens' estimated cost (0 for a model
    without a rate) and the CLI-reported cost as *information* for the run
    log and `harness status`. Usage/rate limits are handled by the adapters."""

    def __init__(
        self,
        *,
        max_usd_per_run: float,
        warn_at_usd: float,
        rate_table: dict[str, ModelRate] | None = None,
        enforce: bool = True,
    ) -> None:
        self._enforce = enforce
        self._max_usd_per_run = max_usd_per_run
        self._warn_at_usd = warn_at_usd
        self._rate_table = rate_table if rate_table is not None else RATE_TABLE
        self._total_spent_usd = 0.0
        self._has_warned = False
        # Parallel sessions (PBH-7): every public method is atomic under this
        # lock, and in-flight sessions hold reservations (a worst-case
        # estimate each) that count against the cap until they are released.
        self._lock = threading.RLock()
        self._reservations: dict[str, float] = {}

    @property
    def enforcing(self) -> bool:
        """False in subscription mode: spend is informational only."""
        return self._enforce

    @property
    def total_spent_usd(self) -> float:
        with self._lock:
            return self._total_spent_usd

    @property
    def reserved_usd(self) -> float:
        """Sum of the reservations of sessions currently in flight."""
        with self._lock:
            return sum(self._reservations.values())

    def reserve(self, key: str, estimate_usd: float) -> None:
        """Hold `estimate_usd` of headroom for one in-flight session (PBH-7).
        Raises `BudgetExceeded` — reserving nothing — if spend so far plus
        everything already reserved plus this estimate would pass the cap, so
        N parallel sessions together can never overshoot `max_usd_per_run`.
        Reserving a key twice replaces its earlier reservation."""
        if not self._enforce:
            return
        with self._lock:
            held = sum(v for k, v in self._reservations.items() if k != key)
            projected = self._total_spent_usd + held + estimate_usd
            if projected > self._max_usd_per_run:
                raise BudgetExceeded(
                    f"cannot start {key}: reserving ${estimate_usd:.4f} on top of "
                    f"${self._total_spent_usd:.4f} spent and ${held:.4f} reserved by running "
                    f"sessions would exceed max_usd_per_run=${self._max_usd_per_run:.4f}"
                )
            self._reservations[key] = estimate_usd

    def release(self, key: str) -> None:
        """Drop a session's reservation (its real cost is already recorded)."""
        with self._lock:
            self._reservations.pop(key, None)

    def check_headroom(self, model: str, *, est_input_tokens: int, max_output_tokens: int) -> None:
        """Raise `BudgetExceeded` *before* a call is made if its worst-case
        cost — the estimated input plus the call's `max_tokens` output
        ceiling — would breach the cap (T-370). This is stricter than
        `record_usage`'s post-call check: it can reject a call the provider
        was never even asked to make."""
        if not self._enforce:
            return
        with self._lock:
            worst_case_cost = estimate_cost_usd(
                model,
                input_tokens=est_input_tokens,
                output_tokens=max_output_tokens,
                rate_table=self._rate_table,
            )
            projected = self._total_spent_usd + worst_case_cost
            if projected > self._max_usd_per_run:
                raise BudgetExceeded(
                    f"worst-case cost ${worst_case_cost:.4f} for the next {model} call would "
                    f"bring projected spend to ${projected:.4f}, exceeding "
                    f"max_usd_per_run=${self._max_usd_per_run:.4f} — call not made. The worst case "
                    "assumes the longest possible answer; for a text stage, "
                    "models.<stage>.max_tokens lowers it"
                )

    def record_usage(self, model: str, *, input_tokens: int, output_tokens: int) -> UsageResult:
        """Add one call's cost, priced from the rate table. In subscription
        mode the price is informational: 0 for a model without a rate."""
        with self._lock:
            if not self._enforce and model not in self._rate_table:
                cost = 0.0
            else:
                cost = estimate_cost_usd(
                    model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    rate_table=self._rate_table,
                )
            return self._add(
                cost,
                lambda: (
                    f"spend ${self._total_spent_usd:.4f} exceeds "
                    f"max_usd_per_run=${self._max_usd_per_run:.4f}"
                ),
            )

    def record_direct_cost(self, source: str, cost_usd: float) -> UsageResult:
        """Add an already-known, self-reported dollar cost to the same
        ledger `record_usage` uses (T-510) — for Stage 3's agent/reviewer
        calls, whose cost is reported by the agent itself rather than
        estimated from a rate table (see DECISIONS.md T-220/T-510: the two
        accounting models must never both apply to the same spend).
        `source` names the caller for the error message only."""
        with self._lock:
            return self._add(
                cost_usd,
                lambda: (
                    f"direct cost ${cost_usd:.4f} from {source} brings total spend to "
                    f"${self._total_spent_usd:.4f}, exceeding "
                    f"max_usd_per_run=${self._max_usd_per_run:.4f}"
                ),
            )

    def ensure_not_exceeded(self) -> None:
        """Before a call without a price estimate: once the budget is
        exceeded, nothing more is started, also not by parallel sessions."""
        with self._lock:
            if self._enforce and self._total_spent_usd > self._max_usd_per_run:
                raise BudgetExceeded(
                    f"spend ${self._total_spent_usd:.4f} already exceeds "
                    f"max_usd_per_run=${self._max_usd_per_run:.4f} — call not made"
                )

    @property
    def max_usd_per_run(self) -> float:
        return self._max_usd_per_run

    def _add(self, cost_usd: float, exceeded: Callable[[], str]) -> UsageResult:
        """Count `cost_usd`; with the lock held. Raises past the cap and warns
        once at the threshold, neither in subscription mode."""
        self._total_spent_usd += cost_usd
        warned = False
        if self._enforce:
            if self._total_spent_usd > self._max_usd_per_run:
                raise BudgetExceeded(exceeded(), cost_usd=cost_usd)
            if not self._has_warned and self._total_spent_usd >= self._warn_at_usd:
                self._has_warned = warned = True
        return UsageResult(cost_usd=cost_usd, total_spent_usd=self._total_spent_usd, warned=warned)
