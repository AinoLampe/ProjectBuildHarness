"""Stand-ins for programs the harness starts by name (`claude`, `docker`, an
editor), that run on Windows too: a `.cmd` file there, a shell script elsewhere."""

import shlex
import sys
from pathlib import Path


def python_launcher(directory: Path, name: str, code: str) -> Path:
    """A program `name` in `directory` that runs the Python `code` with the
    arguments it was given."""
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / f"{name}.py"
    program.write_text(code, encoding="utf-8")
    if sys.platform == "win32":
        launcher = directory / f"{name}.cmd"
        launcher.write_text(f'@"{sys.executable}" "%~dp0{name}.py" %*\n', encoding="utf-8")
    else:
        launcher = directory / name
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(program))} "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)
    return launcher
