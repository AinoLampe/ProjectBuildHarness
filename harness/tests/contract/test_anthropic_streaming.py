"""PBH-50: a high `max_tokens` works. The real SDK client, without a network."""

import json
from typing import Any

import anthropic
import httpx
import pytest

from harness.adapters.anthropic_text import AnthropicTextAdapter
from harness.core.errors import AdapterError


def _sse(events: list[dict[str, Any]]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _events(stop_reason: str = "end_turn") -> list[dict[str, Any]]:
    message: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-8",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 1},
    }
    delta = {"type": "text_delta", "text": "hello"}
    return [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 30_000},
        },
        {"type": "message_stop"},
    ]


OVERLOADED = [{"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}]


class _Server:
    """Answers each request with the next of `replies`."""

    def __init__(self, *replies: list[dict[str, Any]] | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.client = anthropic.Anthropic(
            api_key="test",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(self._handle)),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse(reply)
        )

    def adapter(self, max_tokens: int = 64_000) -> AnthropicTextAdapter:
        return AnthropicTextAdapter(
            self.client,  # type: ignore[arg-type]
            model="claude-opus-4-8",
            max_tokens=max_tokens,
            sleep=lambda _seconds: None,
        )


def test_a_high_max_tokens_is_streamed_with_text_and_usage() -> None:
    server = _Server(_events())

    result = server.adapter().generate("hi", {})

    assert (result.text, result.usage.input_tokens, result.usage.output_tokens) == (
        "hello",
        12,
        30_000,
    )
    assert server.requests[0]["max_tokens"] == 64_000 and server.requests[0]["stream"] is True


def test_a_cut_off_answer_is_still_refused() -> None:
    with pytest.raises(AdapterError, match="truncated at max_tokens"):
        _Server(_events("max_tokens")).adapter().generate("hi", {})


@pytest.mark.parametrize(
    "failure",
    [
        OVERLOADED,
        _events()[:3] + OVERLOADED,
        _events()[:3],  # ends cleanly, but in the middle
        httpx.ReadError("connection lost"),
    ],
)
def test_a_transient_failure_also_within_the_stream_is_retried(
    failure: list[dict[str, Any]] | Exception,
) -> None:
    server = _Server(failure, _events())

    assert server.adapter().generate("hi", {}).text == "hello"
    assert len(server.requests) == 2


def test_an_error_that_is_not_transient_is_not_retried() -> None:
    invalid = [{"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}]
    server = _Server(invalid)

    with pytest.raises(AdapterError, match="API call failed"):
        server.adapter().generate("hi", {})
    assert len(server.requests) == 1
