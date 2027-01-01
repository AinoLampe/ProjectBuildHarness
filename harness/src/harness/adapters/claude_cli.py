"""Shared plumbing for everything that shells out to the `claude` CLI: the
argv of a call, its JSON envelope and what kind of failure it reports, and for a
Claude subscription (PBH-3) credential scrubbing, the login preflight and
recognising usage / rate limits in the CLI's output.

A subscription is not billed per token but has usage and rate limits, so a
limit hit is its own error type (`UsageLimitReached`): short rate limits are
retried with backoff by the adapters; a real usage-window limit is not
retryable and lets the orchestrator pause the run resumably.
"""

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from harness.adapters.text import TokenUsage
from harness.core.errors import AdapterError
from harness.processes import run_process

# Credentials that would take precedence over (or bypass) the subscription
# login — removed from every `claude` subprocess in subscription mode, or the
# run would silently be billed to an API account instead.
API_CREDENTIAL_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "AWS_BEARER_TOKEN_BEDROCK",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_CUSTOM_HEADERS",
    # model overrides would silently beat the per-stage `--model` routing
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
)

# The oldest `claude` major version whose `-p --output-format json` envelope and
# `auth status` command the harness relies on.
MIN_CLAUDE_MAJOR_VERSION = 2

# `claude` lets this variable override `--effort`, so it is removed from a
# call that has an effort configured (PBH-20).
EFFORT_ENV_VAR = "CLAUDE_CODE_EFFORT_LEVEL"

RATE_LIMIT_RETRIES = 3
_RATE_LIMIT_BACKOFF_BASE_S = 5.0


def scrubbed_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of `environ` (default: the process environment) without any API
    credential, so `claude` falls back to the subscription login. The
    subscription's own `CLAUDE_CODE_OAUTH_TOKEN` is kept."""
    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if k not in API_CREDENTIAL_ENV_VARS}


class UsageLimitReached(AdapterError):  # name fixed by the ticket
    """The subscription's rate limit (`kind="rate"`, short, retryable) or usage
    window limit (`kind="usage"`, e.g. the 5-hour window) was hit. `resets_at`
    is the CLI-reported reset time when it gave one."""

    def __init__(
        self, message: str, *, kind: Literal["rate", "usage"], resets_at: str | None = None
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.resets_at = resets_at


# Anchored on the CLI's own wording so ordinary failures that merely mention
# "rate limiting" or "memory limit reached" are not mistaken for a limit.
_USAGE_LIMIT_RE = re.compile(
    r"usage limit reached|(?:5-hour|five-hour|weekly|session|monthly|opus) limit reached"
    r"|hit your (?:\w+ )?limit|out of (?:extra )?usage",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"rate_limit_error|API Error: (?:429|529)|overloaded_error|too many requests"
    r"|rejected \(429\)|temporarily limiting requests|529 Overloaded",
    re.IGNORECASE,
)
_TRANSIENT_RE = re.compile(
    r"API Error: 5\d\d|API Error: Connection|connection error|ECONNRESET|ECONNREFUSED|ETIMEDOUT"
    r"|socket hang up",
    re.IGNORECASE,
)
_EPOCH_RE = re.compile(r"\|\s*(\d{9,13})\b")
_RESETS_RE = re.compile(r"resets?\s*(?:at\s*)?([^\n.|]{1,40})", re.IGNORECASE)


def _epoch_to_iso(raw: str) -> str:
    seconds = int(raw)
    if seconds > 10_000_000_000:  # milliseconds
        seconds //= 1000
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat(timespec="minutes")


def detect_usage_limit(*texts: str) -> UsageLimitReached | None:
    """Recognise a subscription limit in the given CLI output (an error
    envelope's `result`, stderr). Only call this for output of a *failed*
    invocation — a successful answer may legitimately discuss rate limits."""
    blob = "\n".join(t for t in texts if t)
    if not blob.strip():
        return None
    kind: Literal["rate", "usage"]
    if _USAGE_LIMIT_RE.search(blob):
        kind = "usage"
    elif _RATE_LIMIT_RE.search(blob):
        kind = "rate"
    else:
        return None
    resets_at: str | None = None
    epoch = _EPOCH_RE.search(blob)
    if epoch is not None:
        resets_at = _epoch_to_iso(epoch.group(1))
    else:
        resets = _RESETS_RE.search(blob)
        if resets is not None:
            resets_at = resets.group(1).strip()
    label = "usage limit" if kind == "usage" else "rate limit"
    when = f"; resets {resets_at}" if resets_at else ""
    excerpt = blob.strip().splitlines()[0][:200]
    return UsageLimitReached(
        f"Claude subscription {label} reached{when} ({excerpt})", kind=kind, resets_at=resets_at
    )


def is_transient_error(text: str) -> bool:
    """A server or connection error that is worth retrying (rate limits are
    recognised by `detect_usage_limit`)."""
    return _TRANSIENT_RE.search(text) is not None


def rate_limit_delay_s(attempt: int) -> float:
    """Backoff before retry number `attempt` (0-based) of a short rate limit."""
    return _RATE_LIMIT_BACKOFF_BASE_S * (2**attempt)


@dataclass(frozen=True)
class Failure:
    """What kind of failure a call reported: a usage or rate `limit`, a
    `temporary` server or connection error (both can apply, as for a 529), or,
    with neither, a final one."""

    limit: UsageLimitReached | None
    temporary: bool

    @property
    def rate_limited(self) -> bool:
        return self.limit is not None and self.limit.kind == "rate"


def classify_failure(
    reason: str, stderr: str, status: int | None, *, excerpt: int | None = None
) -> Failure:
    """`reason` is what the CLI or the harness says went wrong, `status` the
    HTTP status of the error envelope. `excerpt` cuts the message of a limit
    that only the status shows."""
    limit = detect_usage_limit(reason, stderr)
    if limit is None and status == 429:
        limit = UsageLimitReached(reason[:excerpt], kind="rate")
    temporary = (status is not None and status >= 500) or is_transient_error(reason)
    return Failure(limit, temporary)


def claude_command(
    model: str,
    options: Sequence[str],
    *,
    effort: str | None = None,
    format_first: bool = False,
) -> list[str]:
    """The argv of a `claude -p` call that answers with one JSON envelope."""
    chosen = ["--model", model]
    output = ["--output-format", "json"]
    parts = [*output, *chosen, *options] if format_first else [*options, *chosen, *output]
    return ["claude", "-p", *parts, *(["--effort", effort] if effort else [])]


def as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int | float | str):
        return int(value)
    return default


def as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, int | float | str):
        return float(value)
    return default


@dataclass(frozen=True)
class Envelope:
    """The JSON object `claude -p --output-format json` prints (T-340):
    `{"type": "result", "subtype": "success" | "error_*", "is_error": bool,
    "result": "<final text>", "session_id": str, "total_cost_usd": float,
    "usage": {"input_tokens": int, "output_tokens": int, ...}}`. Re-verify
    if the CLI changes it."""

    data: Mapping[str, object]

    @classmethod
    def parse(cls, text: str) -> "Envelope | None":
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError:
            return None
        return cls(cast("dict[str, object]", parsed)) if isinstance(parsed, dict) else None

    @property
    def flagged(self) -> bool:
        return bool(self.data.get("is_error"))

    @property
    def is_error(self) -> bool:
        """Without an `is_error` field, everything but `success` is one."""
        if "is_error" in self.data:
            return self.flagged
        return self.data.get("subtype") != "success"

    @property
    def subtype(self) -> str:
        return str(self.data.get("subtype") or "")

    @property
    def stop_reason(self) -> str:
        return str(self.data.get("stop_reason") or "")

    @property
    def result(self) -> str:
        """The final text; empty without one."""
        result = self.data.get("result")
        return str(result or "")

    @property
    def text(self) -> str:
        result = self.data.get("result")
        return result if isinstance(result, str) else ""

    def result_or(self, default: str) -> str:
        return str(self.data.get("result", default))

    @property
    def usage(self) -> TokenUsage:
        raw = self.data.get("usage")
        usage = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
        return TokenUsage(
            input_tokens=as_int(usage.get("input_tokens")),
            output_tokens=as_int(usage.get("output_tokens")),
        )

    @property
    def cost_usd(self) -> float:
        return as_float(self.data.get("total_cost_usd"))

    @property
    def api_status(self) -> int | None:
        """The HTTP status an error envelope reports, if any."""
        status = self.data.get("api_error_status")
        return status if isinstance(status, int) else None


@dataclass(frozen=True)
class LoginStatus:
    version: str
    auth_method: str


def _run(
    runner: Callable[[list[str]], "subprocess.CompletedProcess[str]"], command: list[str]
) -> "subprocess.CompletedProcess[str]":
    try:
        return runner(command)
    except FileNotFoundError as exc:
        raise AdapterError(
            "the `claude` CLI is not installed or not on PATH — install Claude Code "
            "(https://docs.claude.com/en/docs/claude-code) and run `claude login`"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise AdapterError(f"`{' '.join(command)}` timed out during the preflight check") from exc
    except OSError as exc:
        raise AdapterError(f"could not run `{' '.join(command)}`: {exc}") from exc


def _default_preflight_runner(command: list[str]) -> "subprocess.CompletedProcess[str]":
    return run_process(command, timeout=60, env=scrubbed_env())


def preflight_subscription(
    runner: Callable[[list[str]], "subprocess.CompletedProcess[str]"] | None = None,
) -> LoginStatus:
    """Fail early, with an instruction, when `claude` is missing, too old, or
    not logged in with a subscription. Runs with the API credentials scrubbed,
    so the result reflects what the real calls will use."""
    run = runner if runner is not None else _default_preflight_runner

    version_proc = _run(run, ["claude", "--version"])
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version_proc.stdout)
    if version_proc.returncode != 0 or match is None:
        raise AdapterError(
            f"`claude --version` failed or printed no version (exit {version_proc.returncode}): "
            f"{(version_proc.stderr or version_proc.stdout).strip()[:200]}"
        )
    version = match.group(0)
    if int(match.group(1)) < MIN_CLAUDE_MAJOR_VERSION:
        raise AdapterError(
            f"claude {version} is too old — the harness needs claude >= "
            f"{MIN_CLAUDE_MAJOR_VERSION}.0.0; update Claude Code"
        )

    login_hint = (
        "run `claude login` (or, for unattended/container use, `claude setup-token` and export "
        "CLAUDE_CODE_OAUTH_TOKEN)"
    )
    status_proc = _run(run, ["claude", "auth", "status"])
    try:
        parsed: object = json.loads(status_proc.stdout)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        raise AdapterError(f"could not determine the claude login status — {login_hint}")
    status = cast("dict[str, object]", parsed)
    if not status.get("loggedIn"):
        raise AdapterError(f"claude is not logged in — {login_hint}")
    auth_method = str(status.get("authMethod", "unknown"))
    if "api" in auth_method.lower() and "key" in auth_method.lower():
        raise AdapterError(
            f"claude is authenticated with an API key (authMethod {auth_method!r}), not a "
            f"subscription — {login_hint}"
        )
    return LoginStatus(version=version, auth_method=auth_method)


def require_effort_support(
    runner: Callable[[list[str]], "subprocess.CompletedProcess[str]"] | None = None,
    command: list[str] | None = None,
) -> None:
    """Raise unless `claude` knows `--effort` (PBH-20). `command` is how its
    help is asked for, e.g. inside the agent's container."""
    run = runner if runner is not None else _default_preflight_runner
    help_proc = _run(run, command or ["claude", "--help"])
    if help_proc.returncode != 0 or "--effort" not in help_proc.stdout:
        raise AdapterError(
            "models.<stage>.effort is set, but this `claude` does not support `--effort` — "
            "update Claude Code, or remove the effort setting"
        )
