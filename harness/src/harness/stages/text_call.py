"""The model calls of the text stages (concept §4): send a prompt, read the
answer as a contract, ask once more when it cannot be read."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from harness.adapters.text import TextStageAdapter
from harness.contracts import parse_structured
from harness.prompts import render_prompt

_REJECTION_HEADING = "Human feedback from a rejected prior attempt — address it:"


def rejection_feedback(feedback: str) -> str:
    return f"{_REJECTION_HEADING}\n{feedback}"


def with_rejection_feedback(prompt: str, feedback: str | None) -> str:
    """`prompt`, with what the user said when rejecting the last attempt."""
    if feedback is None:
        return prompt
    return f"{prompt}\n\n## {rejection_feedback(feedback)}"


@dataclass(frozen=True)
class TextCall:
    adapter: TextStageAdapter
    prompt_version: str
    template_dir: Path | None = None

    def render(self, template: str, variables: dict[str, str]) -> str:
        return render_prompt(
            template, self.prompt_version, variables, template_dir=self.template_dir
        )

    def caller(self, template: str, files: dict[str, str]) -> Callable[[str], str]:
        def call(text: str) -> str:
            return self.adapter.generate(
                text, files, template_name=template, template_version=self.prompt_version
            ).text

        return call

    def structured[T: BaseModel](
        self, template: str, prompt: str, files: dict[str, str], model_cls: type[T]
    ) -> T:
        """The answer to `prompt` as a `model_cls`, with one repeat request."""
        call = self.caller(template, files)
        return parse_structured(call(prompt), model_cls, re_ask=call, task=prompt)
