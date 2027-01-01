"""The v0 `TextStageAdapter` implementation: the Anthropic Messages API
(concept §13, §19 — single provider). Declared input files are injected into
the request as labelled blocks ahead of the prompt; SDK failures are wrapped
as `AdapterError`.

Authentication is via a per-provider API key (or the Claude subscription's
non-interactive Agent SDK credit) — **verify current pricing at run time**,
the autonomous-usage billing model changed mid-2026 (concept §1).
"""

import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Protocol, cast

import anthropic
import httpx

from harness.adapters.text import GenerationResult, TokenUsage, compose_message
from harness.core.errors import AdapterError, AnswerTruncated
from harness.models_catalog import max_output_tokens

# Transient/retriable failure classes (T-420): rate limits, transient
# server-side errors, and connectivity issues are the most common failure
# mode in a long multi-call pipeline and are worth a bounded retry rather
# than aborting the whole run. Anything else (bad request, auth, etc.) is a
# client/config error and is wrapped immediately, never retried.
_RETRYABLE_EXCEPTIONS = (
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.OverloadedError,
    anthropic.APIConnectionError,
    anthropic.APITimeoutError,
)
# an error inside a stream arrives with HTTP status 200: only its type tells
_RETRYABLE_ERROR_TYPES = ("overloaded_error", "api_error", "rate_limit_error")
_MAX_ATTEMPTS = 3
# the answer is not complete: its own limit or the context window ended it
_CUT_OFF_REASONS = ("max_tokens", "model_context_window_exceeded")
_BACKOFF_BASE_SECONDS = 1.0


class _StreamCut(Exception):
    pass


def _is_transient(exc: Exception) -> bool:
    # a connection lost while the answer is streamed is not wrapped by the SDK
    if isinstance(exc, (*_RETRYABLE_EXCEPTIONS, httpx.TransportError, _StreamCut)):
        return True
    if not isinstance(exc, anthropic.APIStatusError):
        return False
    body = cast(object, exc.body)
    if not isinstance(body, dict):
        return False
    error = cast("dict[str, object]", body).get("error")
    if not isinstance(error, dict):
        return False
    return cast("dict[str, object]", error).get("type") in _RETRYABLE_ERROR_TYPES


class _ContentBlockLike(Protocol):
    @property
    def text(self) -> str: ...


class _UsageLike(Protocol):
    @property
    def input_tokens(self) -> int: ...

    @property
    def output_tokens(self) -> int: ...


class _MessageLike(Protocol):
    @property
    def content(self) -> Sequence[_ContentBlockLike]: ...

    @property
    def usage(self) -> _UsageLike: ...

    @property
    def stop_reason(self) -> str | None: ...


class _StreamLike(Protocol):
    def get_final_message(self) -> _MessageLike: ...


class _MessagesApiLike(Protocol):
    def stream(
        self,
        *,
        model: str,
        max_tokens: int,
        messages: list[dict[str, str]],
        output_config: dict[str, str] = ...,
    ) -> AbstractContextManager[_StreamLike]: ...


class _AnthropicClientLike(Protocol):
    @property
    def messages(self) -> _MessagesApiLike: ...


class AnthropicTextAdapter:
    """Wraps an Anthropic-Messages-API-shaped client. The client is injected
    so contract tests can substitute a double without any network access."""

    def __init__(
        self,
        client: _AnthropicClientLike,
        model: str,
        max_tokens: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        effort: str | None = None,
    ) -> None:
        self._client = client
        self._model = model
        # unset: no limit of the harness's own, only the model's (PBH-93)
        self._max_tokens = max_tokens or max_output_tokens(model, subscription=False)
        self._sleep = sleep
        self._effort = effort

    @classmethod
    def from_api_key(
        cls, model: str, max_tokens: int | None = None, effort: str | None = None
    ) -> "AnthropicTextAdapter":
        """Build a real adapter authenticated via `ANTHROPIC_API_KEY` (or
        whatever credential the installed SDK resolves by default)."""
        # The real SDK client is structurally close to _AnthropicClientLike but its
        # content-block union type isn't a literal match (some blocks lack `.text`,
        # handled defensively in `generate()`); cast at this one true boundary.
        client = cast(_AnthropicClientLike, anthropic.Anthropic())
        return cls(client, model, max_tokens, effort=effort)

    def generate(
        self,
        prompt: str,
        files: dict[str, str],
        *,
        template_name: str = "",
        template_version: str = "",
    ) -> GenerationResult:
        content = compose_message(prompt, files)
        message = self._create_with_retry(content)

        if message.stop_reason in _CUT_OFF_REASONS:
            raise AnswerTruncated(
                f"response truncated at max_tokens={self._max_tokens} output tokens "
                f"(stop_reason='{message.stop_reason}'); the harness never treats truncated text "
                "as complete — raise or remove models.<stage>.max_tokens (unset: the model's own "
                "maximum), or shorten the expected output",
                input_tokens=message.usage.input_tokens,
                output_tokens=message.usage.output_tokens,
            )

        text = "".join(
            block.text for block in message.content if getattr(block, "text", None) is not None
        )
        usage = TokenUsage(
            input_tokens=message.usage.input_tokens, output_tokens=message.usage.output_tokens
        )
        return GenerationResult(text=text, usage=usage)

    def _create_with_retry(self, content: str) -> _MessageLike:
        # only sent when configured, so other calls stay as they were (PBH-20)
        extra: dict[str, dict[str, str]] = (
            {"output_config": {"effort": self._effort}} if self._effort else {}
        )
        for attempt in range(_MAX_ATTEMPTS):
            try:
                # streamed: the SDK refuses a high max_tokens otherwise (PBH-50)
                with self._client.messages.stream(
                    model=self._model,
                    max_tokens=self._max_tokens,
                    messages=[{"role": "user", "content": content}],
                    **extra,
                ) as stream:
                    message = stream.get_final_message()
                # the SDK returns what it has when the stream just ends early
                if message.stop_reason is None:
                    raise _StreamCut("the answer's stream ended before the answer was complete")
                return message
            except Exception as exc:  # noqa: BLE001 -- adapter boundary: translate any
                # SDK failure into the harness's typed AdapterError (guidelines §3).
                if not _is_transient(exc):
                    raise AdapterError(f"Anthropic API call failed: {exc}") from exc
                if attempt == _MAX_ATTEMPTS - 1:
                    raise AdapterError(
                        f"Anthropic API call failed after {_MAX_ATTEMPTS} attempts "
                        f"(transient): {exc}"
                    ) from exc
                self._sleep(_BACKOFF_BASE_SECONDS * (2**attempt))
        raise AdapterError(f"Anthropic API call failed after {_MAX_ATTEMPTS} attempts")
