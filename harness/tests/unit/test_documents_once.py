"""PBH-64: every input document is in a call exactly once."""

from pathlib import Path

import pytest

from harness.adapters.text import compose_message
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.pipeline import setup_orchestrator


def test_every_document_of_a_run_is_sent_once(tmp_path: Path) -> None:
    orchestrator, _folder, text, _coding = setup_orchestrator(tmp_path, config_text=CONFIG_YAML)

    orchestrator.run()

    assert len(text.calls) >= 6
    for (template, _version), (prompt, files) in zip(text.templates, text.calls, strict=True):
        message = compose_message(prompt, files)
        for name, content in files.items():
            if content.strip():
                # as whole lines: a short document can also be quoted within one
                block = f"\n{content.strip()}\n"
                assert f"\n{message}\n".count(block) == 1, (template, name)


def test_a_document_the_prompt_lacks_is_attached_with_its_name() -> None:
    # e.g. an own template without the placeholder, or asking again
    files = {"concept.md": "# Concept\nbody\n", "other.md": "kept"}

    message = compose_message("Judge it.\nConcept:\n# Concept\nbody\n\nDone.", files)

    assert message.startswith("--- other.md ---\nkept")
    assert "--- concept.md ---" not in message and message.count("# Concept") == 1
    assert "--- concept.md ---\n# Concept" in compose_message("Your answer was invalid.", files)


def test_a_word_that_merely_occurs_in_the_prompt_does_not_replace_a_document() -> None:
    message = compose_message("Keep it short.", {"instructions.md": "short"})

    assert "--- instructions.md ---\nshort" in message


def test_two_documents_with_the_same_text_are_attached_once() -> None:
    files = {"requirements.md": "build it", "requirements-normalised.md": "build it"}

    message = compose_message("Go.", files)

    assert message.count("build it") == 1
    assert "--- requirements.md, requirements-normalised.md ---" in message


def test_the_order_of_prompt_and_documents_is_unchanged() -> None:
    assert compose_message("p", {}) == "p"
    assert compose_message("p", {"a": "A", "b": "B"}) == "--- a ---\nA\n\n--- b ---\nB\n\np"


@pytest.mark.parametrize(
    "document", ["Build an app.  \n", "    - one\n    - two\n", "\n\nx: 1\n\n"]
)
def test_surrounding_white_space_does_not_send_a_document_twice(document: str) -> None:
    prompt = f"Read this:\n{document}\nThen answer."

    assert compose_message(prompt, {"requirements.md": document}) == prompt
