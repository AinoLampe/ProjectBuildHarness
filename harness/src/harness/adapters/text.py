"""The seam decoupling text stages (concept, guidelines, tickets) from any
provider (concept §13). `generate()` receives only the prompt and the
declared input files' content — never ambient context — and returns the
generated text *and* token usage, which the run log and budget guard need.
"""

from dataclasses import dataclass
from typing import Protocol


def compose_message(prompt: str, files: dict[str, str]) -> str:
    """The message of a text call: the declared documents, then the prompt. A
    document the prompt already contains as whole lines is not attached again,
    so that each is sent once (PBH-64); one it does not contain — an own
    template without the placeholder, a re-ask — still is."""
    attached: dict[str, list[str]] = {}
    for name, text in files.items():
        # templates insert the raw text: only surrounding blank lines may differ
        body = text.strip("\n")
        if not text.strip() or f"\n{body}\n" in f"\n{prompt}\n":
            continue
        attached.setdefault(text, []).append(name)
    if not attached:
        return prompt
    blocks = "\n\n".join(f"--- {', '.join(names)} ---\n{text}" for text, names in attached.items())
    return f"{blocks}\n\n{prompt}"


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class GenerationResult:
    text: str
    usage: TokenUsage
    # The cost the provider itself reported, when it does (the `claude` CLI's
    # `total_cost_usd`); `None` for providers that only report tokens. Used for
    # informational accounting in subscription mode (PBH-3).
    cost_usd: float | None = None


def truncated_message(max_tokens: int, stop_reason: object) -> str:
    return (
        f"response truncated at max_tokens={max_tokens} output tokens "
        f"(stop_reason='{stop_reason}'); the harness never treats truncated text as "
        "complete — raise or remove models.<stage>.max_tokens (unset: the model's own "
        "maximum), or shorten the expected output"
    )


class TextStageAdapter(Protocol):
    """Anything that can turn a prompt + declared input files into text.

    `template_name`/`template_version` are optional identity metadata for
    the prompt being rendered (T-310) — implementations are not required to
    act on them, but a recording wrapper (the orchestrator's) uses them to
    attribute `run.log` entries to the template that produced the call."""

    def generate(
        self,
        prompt: str,
        files: dict[str, str],
        *,
        template_name: str = "",
        template_version: str = "",
    ) -> GenerationResult: ...
