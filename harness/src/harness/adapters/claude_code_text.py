"""`TextStageAdapter` on top of the Claude Code CLI (PBH-3): the text stages
(requirements, concept, guidelines, tickets) run through `claude -p` on the
user's Claude subscription — no API key.

To keep the concept §13 contract ("only the prompt + the declared input files
reach the model, no ambient context"), every call runs with all tools
disabled, no session persistence, no settings/MCP/skills, in a fresh empty
temporary directory (so no project CLAUDE.md is discovered), and with the API
credentials scrubbed from the environment. The prompt travels via stdin.

`max_tokens` is passed to the CLI as `CLAUDE_CODE_MAX_OUTPUT_TOKENS`, unset as
the model's maximum (the CLI's own default can be lower); a
response the CLI reports as cut off at that ceiling is never returned as
complete.
"""

import json
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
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
from harness.adapters.claude_code import as_float, envelope_is_error, usage_from_envelope
from harness.adapters.text import GenerationResult, compose_message
from harness.core.errors import AdapterError, AnswerTruncated
from harness.models_catalog import max_output_tokens
from harness.processes import run_process

# (command, cwd, stdin text, environment) -> completed process
TextProcessRunner = Callable[
    [list[str], Path, str, Mapping[str, str]], "subprocess.CompletedProcess[str]"
]

_MAX_ATTEMPTS = 3
_BACKOFF_BASE_S = 1.0
_TRUNCATION_MARKERS = ("max_tokens", "max_output", "context_window_exceeded")


def _default_runner(timeout_s: float) -> TextProcessRunner:
    def runner(
        command: list[str], cwd: Path, stdin: str, env: Mapping[str, str]
    ) -> "subprocess.CompletedProcess[str]":
        return run_process(command, cwd=cwd, input=stdin, timeout=timeout_s, env=env)

    return runner


class _Transient(Exception):
    """Internal: a retriable failure of one attempt."""


class ClaudeCodeTextAdapter:
    def __init__(
        self,
        model: str,
        max_tokens: int | None = None,
        *,
        # the longest answer (128,000 tokens) takes well over half an hour (PBH-93)
        timeout_s: float = 3600.0,
        process_runner: TextProcessRunner | None = None,
        sleep: Callable[[float], None] = time.sleep,
        environ: Mapping[str, str] | None = None,
        effort: str | None = None,
    ) -> None:
        self._model = model
        # unset: no limit of the harness's own, only the model's (PBH-93)
        self._max_tokens = max_tokens or max_output_tokens(model, subscription=True)
        self._timeout_s = timeout_s
        self._runner = process_runner if process_runner is not None else _default_runner(timeout_s)
        self._sleep = sleep
        self._environ = environ
        self._effort = effort

    @property
    def model(self) -> str:
        return self._model

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def generate(
        self,
        prompt: str,
        files: dict[str, str],
        *,
        template_name: str = "",
        template_version: str = "",
    ) -> GenerationResult:
        message = compose_message(prompt, files)
        envelope = self._call_with_retry(message)

        if self._is_truncated(envelope) or self._hit_output_ceiling(envelope):
            usage = usage_from_envelope(envelope)
            raise AnswerTruncated(
                f"response truncated at max_tokens={self._max_tokens} output tokens "
                "(stop_reason='max_tokens'); the harness never treats truncated text as "
                "complete — raise or remove models.<stage>.max_tokens (unset: the model's own "
                "maximum), or shorten the expected output",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=as_float(envelope.get("total_cost_usd")),
            )
        result = envelope.get("result")
        return GenerationResult(
            text=result if isinstance(result, str) else "",
            usage=usage_from_envelope(envelope),
            cost_usd=as_float(envelope.get("total_cost_usd")),
        )

    def _command(self) -> list[str]:
        return [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--model",
            self._model,
            "--tools",
            "",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            *(["--effort", self._effort] if self._effort else []),
        ]

    def _env(self) -> dict[str, str]:
        env = scrubbed_env(self._environ)
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(self._max_tokens)
        # no user/project CLAUDE.md memory: only the prompt + declared files
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
        if self._effort:
            env.pop(EFFORT_ENV_VAR, None)
        return env

    def _call_with_retry(self, message: str) -> dict[str, object]:
        rate_limit_retries = 0
        transient_attempts = 0
        while True:
            try:
                return self._attempt(message)
            except UsageLimitReached as limit:
                if limit.kind == "usage" or rate_limit_retries >= RATE_LIMIT_RETRIES:
                    raise
                self._sleep(rate_limit_delay_s(rate_limit_retries))
                rate_limit_retries += 1
            except _Transient as exc:
                transient_attempts += 1
                if transient_attempts >= _MAX_ATTEMPTS:
                    raise AdapterError(
                        f"claude -p failed after {_MAX_ATTEMPTS} attempts (transient): {exc}"
                    ) from exc
                self._sleep(_BACKOFF_BASE_S * (2 ** (transient_attempts - 1)))

    def _attempt(self, message: str) -> dict[str, object]:
        with tempfile.TemporaryDirectory(prefix="harness-text-") as empty_cwd:
            try:
                completed = self._runner(self._command(), Path(empty_cwd), message, self._env())
            except subprocess.TimeoutExpired as exc:
                # not retried: it would take as long again and use up the
                # subscription's usage each time
                raise AdapterError(f"claude -p timed out after {self._timeout_s}s") from exc
            except OSError as exc:
                raise AdapterError(f"failed to invoke claude -p: {exc}") from exc

        envelope = self._parse(completed.stdout)
        if envelope is None:
            limit = detect_usage_limit(completed.stdout, completed.stderr)
            if limit is not None and completed.returncode != 0:
                raise limit
            if completed.returncode != 0:
                raise _Transient(
                    f"exit {completed.returncode}: {(completed.stderr or completed.stdout)[:300]!r}"
                )
            raise _Transient(f"non-JSON output: {completed.stdout[:300]!r}")
        if envelope_is_error(envelope) or completed.returncode != 0:
            if self._is_truncated(envelope):
                return envelope  # reported as truncation by generate()
            reason = str(envelope.get("result") or completed.stderr or completed.stdout)
            status = api_error_status(envelope)
            limit = detect_usage_limit(reason, completed.stderr)
            if limit is None and status == 429:
                limit = UsageLimitReached(reason[:500], kind="rate")
            if limit is not None:
                raise limit
            if (status is not None and status >= 500) or is_transient_error(reason):
                raise _Transient(reason[:300])
            raise AdapterError(f"claude -p reported an error: {reason[:500]}")
        return envelope

    @staticmethod
    def _parse(text: str) -> dict[str, object] | None:
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError:
            return None
        return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None

    @staticmethod
    def _is_truncated(envelope: dict[str, object]) -> bool:
        markers = (str(envelope.get("stop_reason") or ""), str(envelope.get("subtype") or ""))
        return any(marker in value for value in markers for marker in _TRUNCATION_MARKERS)

    def _hit_output_ceiling(self, envelope: dict[str, object]) -> bool:
        """Fail closed: an envelope that does not state why generation stopped
        and whose output reached the ceiling may have been cut off."""
        if envelope.get("stop_reason"):
            return False
        return usage_from_envelope(envelope).output_tokens >= self._max_tokens
