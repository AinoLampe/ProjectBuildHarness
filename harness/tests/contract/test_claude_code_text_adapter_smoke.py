"""Opt-in smoke test: a real `claude -p` text call on the subscription
(PBH-16). Skipped unless HARNESS_LIVE_CLAUDE=1 and `claude` is installed *and*
logged in; never needs `ANTHROPIC_API_KEY` (the adapter scrubs it)."""

import os
import shutil

import pytest

from harness.adapters.claude_cli import preflight_subscription
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.core.errors import AdapterError


def _logged_in() -> bool:
    # opt-in: a live call spends subscription quota, so it needs an explicit flag
    if os.environ.get("HARNESS_LIVE_CLAUDE") != "1" or shutil.which("claude") is None:
        return False
    try:
        preflight_subscription()
    except AdapterError:
        return False
    return True


pytestmark = pytest.mark.skipif(
    not _logged_in(), reason="opt-in: set HARNESS_LIVE_CLAUDE=1 with a logged-in `claude` CLI"
)


def test_real_text_generation_returns_text_and_usage() -> None:
    adapter = ClaudeCodeTextAdapter("haiku", max_tokens=200)
    result = adapter.generate(
        "Reply with exactly the word: pong", {"note.md": "The user wants a connectivity check."}
    )
    assert "pong" in result.text.lower()
    assert result.usage.output_tokens > 0
    assert result.cost_usd is not None
