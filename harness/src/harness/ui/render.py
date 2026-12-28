"""Documents for the approval page (PBH-34). Their text comes from a model, so
it is rendered without raw HTML and without images, on the server."""

import difflib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererProtocol
from markdown_it.token import Token

from harness.folder import ProjectFolder

_OVERVIEW = "000-overview.md"


def _link_open(
    renderer: RendererProtocol, tokens: Sequence[Token], index: int, options: Any, env: Any
) -> str:
    tokens[index].attrSet("target", "_blank")
    tokens[index].attrSet("rel", "noopener noreferrer")
    return renderer.renderToken(tokens, index, options, env)  # pyright: ignore


def _renderer() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    md.add_render_rule("link_open", _link_open)
    return md


_MD = _renderer()


def html(text: str) -> str:
    return str(_MD.render(text))


def diff(before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(), after.splitlines(), "before", "after", lineterm=""
    )
    return "\n".join(lines)


def tickets(project: Path) -> list[dict[str, str]]:
    """All epics and tickets: the overview is approved, these can be read."""
    folder = ProjectFolder(project)
    found: list[dict[str, str]] = []
    for path in sorted(folder.spec_tickets_dir.rglob("*.md")):
        if path.name == _OVERVIEW or not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        found.append(
            {"name": path.relative_to(folder.spec_tickets_dir).as_posix(), "html": html(text)}
        )
    return found
