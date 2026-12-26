"""Multi-line text entry through the user's editor (T-630).

`click.edit` would do this, but typer no longer ships click as an
importable dependency, so the harness carries the few lines itself: a temp
file opened in `$VISUAL` / `$EDITOR` (default `vi`, on Windows
`notepad`)."""

import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from harness.processes import resolved


def editor_command(editor: str) -> list[str]:
    """`VISUAL` / `EDITOR` as program and arguments. On Windows a backslash is
    part of a path, not an escape, and `code.cmd` needs to be resolved."""
    if sys.platform != "win32":
        return shlex.split(editor)
    parts = [part.strip('"') for part in shlex.split(editor, posix=False)]
    return resolved(parts)


def edit_text(initial: str) -> str | None:
    """Open `initial` in the editor and return the saved text, or `None` if
    the editor could not be run or exited unsuccessfully (an abandoned
    edit)."""
    editor = (
        os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or ("notepad" if sys.platform == "win32" else "vi")
    )
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "harness-edit.md"
        path.write_text(initial, encoding="utf-8")
        try:
            completed = subprocess.run([*editor_command(editor), str(path)], check=False)
        except (OSError, ValueError) as exc:
            print(
                f"Could not start the editor {editor!r} ({exc}); set VISUAL or EDITOR.",
                file=sys.stderr,
            )
            return None
        if completed.returncode != 0:
            return None
        return path.read_text(encoding="utf-8")
