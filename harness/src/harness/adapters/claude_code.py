"""The v0 `CodingAgentAdapter` implementation: Claude Code run headlessly via
`claude -p` (concept §10, §13). A single adapter exposes two entry points
distinguished only by their arguments:

- `run()` — the implementer path: read/write tools, `config.models.implement`.
- `review()` — the reviewer path: a brand-new `claude -p` process (no
  `--resume`/`--continue`), read-only tools, `config.models.review`, fed only
  the orchestrator-assembled prompt — never the implementer's session.

A fresh process is the strongest available context isolation: the reviewer
cannot have seen the implementer's reasoning (concept §10.3 design note).

By default `claude -p` runs on the host behind a best-effort deny-list. With
`agent_in_container` (T-740, opt-in) the same argv runs inside the sandbox
container — `docker run ... claude -p ...` with the agent network policy and
the credential passed by name — so confinement is enforced by the container
rather than by pattern matching. The container image must contain a `claude`
binary (the `harness.invalid/devcontainer` image, concept §20 image item).
"""

import json
import os
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from harness.adapters.claude_cli import (
    EFFORT_ENV_VAR,
    RATE_LIMIT_RETRIES,
    UsageLimitReached,
    api_error_status,
    detect_usage_limit,
    is_transient_error,
    rate_limit_delay_s,
    scrubbed_env,
)
from harness.adapters.coding import AgentResult
from harness.adapters.text import TokenUsage
from harness.contracts import Finding, ReviewFindings, parse_structured
from harness.core.errors import AdapterError, AgentCallFailed, StageError
from harness.processes import run_process
from harness.sandbox import Sandbox

_IMPLEMENT_TOOLS = ("Read", "Edit", "Write", "Bash", "Glob", "Grep")
_REVIEW_TOOLS = ("Read", "Glob", "Grep")

# Best-effort deny-list for host-endangering Bash patterns (T-380). Read/
# Write/Edit are already scoped to the cwd by the CLI's own default file-
# tool confinement; Bash is a general shell and is not — these patterns
# block the most common ways an agent could escape the project root or
# damage the host. This is a documented residual risk, not a guarantee: a
# determined or confused agent can still find Bash invocations these
# patterns don't match. The real fix — running `claude` itself inside the
# sandbox container — is the opt-in `agent_in_container` mode (T-740); the
# deny-list stays in both modes as defence in depth.
_DISALLOWED_BASH_PATTERNS = (
    "Bash(rm -rf /*)",
    "Bash(rm -rf /)",
    "Bash(rm -rf ~*)",
    "Bash(sudo:*)",
    "Bash(cd /)",
    "Bash(> /dev/sda)",
    "Bash(curl * | sh)",
    "Bash(curl * | bash)",
)


def _read_deny_rules(project_root: Path) -> list[str]:
    """The `Read(...)` deny rules of the user's and the project's settings. The
    reviewer loads no settings, and must still not read what they protect."""
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    rules: list[str] = []
    for path in (
        config_dir / "settings.json",
        project_root / ".claude" / "settings.json",
        project_root / ".claude" / "settings.local.json",
    ):
        try:
            deny = json.loads(path.read_text(encoding="utf-8"))["permissions"]["deny"]
            rules += [str(rule) for rule in deny if str(rule).startswith("Read")]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return list(dict.fromkeys(rules))


# (command, cwd, stdin text) -> completed process. The prompt travels on stdin:
# as an argument it is limited to 128 KiB on Linux and ~32,000 characters on
# Windows, and other users could read it in the process list (PBH-49).
ProcessRunner = Callable[[list[str], Path, str], "subprocess.CompletedProcess[str]"]

# `claude -p --output-format json` emits one JSON envelope: {"type": "result",
# "subtype": "success" | "error_*", "is_error": bool, "result": "<final text>",
# "session_id": str, "total_cost_usd": float, "usage": {"input_tokens": int,
# "output_tokens": int, ...}} (T-340; verified against the installed CLI's
# documented schema at implementation time — re-verify if the CLI changes it).


@dataclass(frozen=True)
class ReviewResult:
    """A reviewer turn's outcome (T-650): the findings ledger plus usage and
    the real cost from the CLI envelope. `passed`/`reasons` are derived, so
    `ReviewerVerdictLike` consumers keep working."""

    findings: ReviewFindings
    usage: TokenUsage
    cost_usd: float = 0.0

    @property
    def passed(self) -> bool:
        return self.findings.verdict == "pass"

    @property
    def reasons(self) -> list[str]:
        return [f.render() for f in self.findings.unresolved()]


class EnvelopeError(AdapterError):
    """`claude -p` did not return its JSON envelope."""


def _unparseable_review(usage: TokenUsage, cost_usd: float) -> ReviewResult:
    return ReviewResult(
        findings=ReviewFindings(
            verdict="changes_requested",
            findings=[
                Finding(
                    id="F-RPT-1",
                    severity="blocker",
                    category="other",
                    description="reviewer output was not a valid ReviewFindings JSON object",
                    required_action="re-run the review",
                )
            ],
            summary="reviewer output could not be parsed",
        ),
        usage=usage,
        cost_usd=cost_usd,
    )


def _make_default_process_runner(timeout_s: float, *, subscription: bool = False) -> ProcessRunner:
    """`subscription`: run with the API credentials removed from the
    environment, so `claude` uses the subscription login (PBH-3)."""

    def runner(command: list[str], cwd: Path, stdin: str) -> "subprocess.CompletedProcess[str]":
        env = scrubbed_env() if subscription else None
        if "--effort" in command:
            env = dict(os.environ) if env is None else env
            env.pop(EFFORT_ENV_VAR, None)
        return run_process(command, cwd=cwd, input=stdin, timeout=timeout_s, env=env)

    return runner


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


def usage_from_envelope(envelope: dict[str, object]) -> TokenUsage:
    usage_obj = envelope.get("usage")
    usage_dict = cast("dict[str, object]", usage_obj) if isinstance(usage_obj, dict) else {}
    return TokenUsage(
        input_tokens=as_int(usage_dict.get("input_tokens")),
        output_tokens=as_int(usage_dict.get("output_tokens")),
    )


def envelope_is_error(envelope: dict[str, object]) -> bool:
    if "is_error" in envelope:
        return bool(envelope["is_error"])
    return envelope.get("subtype") != "success"


@dataclass
class ClaudeCodeAdapter:
    """`project_root` is the cwd for `review()` (which has no workdir
    parameter per the protocol it does not implement); `run()` receives its
    workdir explicitly, per `CodingAgentAdapter`. `process_runner` is
    injected so contract tests never spawn a real `claude` process; when
    omitted, the default runner enforces `command_timeout_s` (T-380)."""

    project_root: Path
    implement_model: str
    review_model: str
    command_timeout_s: float = 1800.0
    process_runner: ProcessRunner | None = None
    # In-container mode (T-740): the sandbox whose container runs the agent,
    # which host environment variables reach it (by name), and the switch.
    sandbox: Sandbox | None = None
    agent_in_container: bool = False
    agent_env_passthrough: list[str] = field(default_factory=lambda: ["ANTHROPIC_API_KEY"])
    # Subscription mode (PBH-3): the default runner scrubs API credentials from
    # the environment, and a usage/rate limit in the output raises
    # `UsageLimitReached` (short rate limits are retried with backoff first).
    subscription: bool = False
    sleep: Callable[[float], None] = time.sleep
    # Reasoning effort per role (PBH-20); `None` adds no option.
    implement_effort: str | None = None
    review_effort: str | None = None

    def __post_init__(self) -> None:
        if self.agent_in_container and self.sandbox is None:
            raise AdapterError("agent_in_container needs the sandbox whose container runs claude")
        if self.process_runner is None:
            self.process_runner = _make_default_process_runner(
                self.command_timeout_s, subscription=self.subscription
            )

    def with_root(self, root: Path, *, read_only: Sequence[Path] = ()) -> "ClaudeCodeAdapter":
        """A copy of this adapter working in `root` (PBH-6): `review()` /
        `inspect()` run there, and the in-container agent mounts a sandbox
        rooted there — one per parallel session's git worktree."""
        return replace(
            self,
            project_root=root,
            sandbox=self.sandbox.for_root(root, read_only=read_only)
            if self.sandbox is not None
            else None,
        )

    def run(self, workdir: Path, prompt: str, sandbox: Sandbox) -> AgentResult:
        sandbox.confine(workdir)
        command = [
            "claude",
            "-p",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join(_IMPLEMENT_TOOLS),
            "--disallowedTools",
            ",".join(_DISALLOWED_BASH_PATTERNS),
            "--model",
            self.implement_model,
            "--output-format",
            "json",
        ]
        if self.implement_effort:
            command += ["--effort", self.implement_effort]
        completed = self._invoke(command, prompt, workdir, sandbox)
        envelope = self._parse_json_or_raise(completed.stdout)

        return AgentResult(
            success=not envelope_is_error(envelope),
            summary=str(envelope.get("result", completed.stdout)),
            usage=usage_from_envelope(envelope),
            cost_usd=as_float(envelope.get("total_cost_usd")),
        )

    def inspect(self, prompt: str) -> AgentResult:
        """A fresh, read-only `claude -p` over the project root (T-610) —
        the shared primitive behind the survey (and, T-650, the reviewer)."""
        command = [
            "claude",
            "-p",
            "--permission-mode",
            "dontAsk",
            # --tools limits which tools exist; --allowedTools only permits
            # them. No settings or MCP servers, which could add to both (PBH-62).
            "--tools",
            ",".join(_REVIEW_TOOLS),
            "--allowedTools",
            ",".join(_REVIEW_TOOLS),
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--model",
            self.review_model,
            "--output-format",
            "json",
        ]
        if self.review_effort:
            command += ["--effort", self.review_effort]
        if denied := _read_deny_rules(self.project_root):
            command += ["--disallowedTools", ",".join(denied)]
        completed = self._invoke(command, prompt, self.project_root)
        envelope = self._parse_json_or_raise(completed.stdout)
        return AgentResult(
            success=not envelope_is_error(envelope),
            summary=str(envelope.get("result", completed.stdout)),
            usage=usage_from_envelope(envelope),
            cost_usd=as_float(envelope.get("total_cost_usd")),
        )

    def review(
        self,
        ticket: str,
        diff_paths: list[Path],
        criteria: str,
        objective_results: str,
        prompt: str,
    ) -> ReviewResult:
        """A fresh read-only process (via `inspect`) whose final message is
        a `ReviewFindings` ledger. No re-ask process: an unparseable ledger
        becomes a synthetic `F-RPT-1` blocker and the next round re-invokes
        the reviewer anyway (T-650)."""
        try:
            result = self.inspect(prompt)
        except EnvelopeError:
            return _unparseable_review(TokenUsage(0, 0), 0.0)
        try:
            findings = parse_structured(result.summary, ReviewFindings)
        except StageError:
            return _unparseable_review(result.usage, result.cost_usd)
        return ReviewResult(findings=findings, usage=result.usage, cost_usd=result.cost_usd)

    def _container_command(self, command: list[str], cwd: Path, sandbox: Sandbox) -> list[str]:
        """The `docker run ... claude -p ...` argv for in-container mode.
        The agent works at the container's mount path, i.e. the project root;
        its network is `agent_network` and its credentials travel by name."""
        if cwd.resolve() != sandbox.root:
            raise AdapterError(
                f"the in-container agent runs at the project root ({sandbox.root}), not {cwd}"
            )
        return sandbox.build_docker_command(
            command,
            network=sandbox.agent_network,
            env=self.agent_env_passthrough,
            stdin=True,
        )

    def _invoke(
        self, command: list[str], prompt: str, cwd: Path, sandbox: Sandbox | None = None
    ) -> "subprocess.CompletedProcess[str]":
        assert self.process_runner is not None  # guaranteed by __post_init__
        box: Sandbox | None = None
        if self.agent_in_container:
            box = sandbox or self.sandbox
            assert box is not None  # guaranteed by __post_init__
            command = self._container_command(command, cwd, box)
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            last = attempt == RATE_LIMIT_RETRIES
            try:
                completed = self.process_runner(command, cwd, prompt)
            except subprocess.TimeoutExpired as exc:
                raise AgentCallFailed(
                    f"claude -p timed out after {self.command_timeout_s}s"
                ) from exc
            except OSError as exc:
                raise AgentCallFailed(f"failed to invoke claude -p: {exc}") from exc
            if box is not None:
                # PBH-40: a container that cannot run the agent is a setup
                # problem, not an unparseable answer
                box.check_setup(["claude"], completed.returncode, completed.stderr)
            failure = self._failure(completed)
            if failure is None:
                return completed
            # PBH-42: temporary errors are retried in both backends
            status = failure.api_status
            limit = detect_usage_limit(str(failure), completed.stderr)
            if limit is None and status == 429:
                limit = UsageLimitReached(str(failure), kind="rate")
            if limit is not None and self.subscription:
                if limit.kind == "usage" or last:
                    raise limit
            elif last or not (
                (limit is not None and limit.kind == "rate")
                or (status is not None and status >= 500)
                or is_transient_error(str(failure))
            ):
                raise failure
            self.sleep(rate_limit_delay_s(attempt))
        raise AssertionError("unreachable")  # pragma: no cover

    def _failure(self, completed: "subprocess.CompletedProcess[str]") -> AgentCallFailed | None:
        """The error of a call that produced no answer: a non-zero exit or an
        error envelope. An answer that merely cannot be parsed is not one."""
        envelope = self._parse_json(completed.stdout)
        if envelope is None:
            if completed.returncode == 0:
                return None
            reason = (completed.stderr or completed.stdout).strip()
            return AgentCallFailed(
                f"claude -p failed (exit code {completed.returncode}): {reason[:1000]}"
            )
        subtype = str(envelope.get("subtype") or "")
        if not (
            completed.returncode != 0 or envelope.get("is_error") or subtype.startswith("error")
        ):
            return None
        reason = str(envelope.get("result") or completed.stderr.strip() or subtype)
        usage = usage_from_envelope(envelope)
        failed = AgentCallFailed(
            f"claude -p reported an error: {reason[:1000]}",
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=as_float(envelope.get("total_cost_usd")),
        )
        failed.api_status = api_error_status(envelope)
        return failed

    @staticmethod
    def _parse_json(text: str) -> dict[str, object] | None:
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError:
            return None
        return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None

    def _parse_json_or_raise(self, text: str) -> dict[str, object]:
        parsed = self._parse_json(text)
        if parsed is None:
            raise EnvelopeError(f"claude -p returned non-JSON output: {text!r}")
        return parsed
