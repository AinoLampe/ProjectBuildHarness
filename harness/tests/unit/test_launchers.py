"""PBH-61: programs that are started by name and arrive as launcher scripts:
`claude` installed by npm (`claude.cmd` on Windows) and the user's editor."""

import os
import shlex
import sys
from pathlib import Path

import pytest

from harness.adapters.claude_cli import API_CREDENTIAL_ENV_VARS, preflight_subscription
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.core.errors import AdapterError
from harness.editor import edit_text
from harness.processes import resolved, run_process
from harness.sandbox import Sandbox

# Opt-in, because it starts the installed CLI. CI sets it where it installs one.
needs_claude = pytest.mark.skipif(
    os.environ.get("HARNESS_TEST_CLAUDE_CLI") != "1",
    reason="set HARNESS_TEST_CLAUDE_CLI=1 to start the installed `claude`",
)


@pytest.fixture
def no_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing to authenticate with, so no model can be called."""
    for name in (*API_CREDENTIAL_ENV_VARS, "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


@needs_claude
def test_the_installed_claude_starts(no_credentials: None) -> None:
    result = run_process(["claude", "--version"], timeout=120)

    assert result.returncode == 0 and "Claude Code" in result.stdout, result.stderr
    if sys.platform == "win32":
        assert resolved(["claude"])[0].lower().endswith(".cmd")


@needs_claude
def test_the_preflight_reaches_the_installed_claude(no_credentials: None) -> None:
    with pytest.raises(AdapterError, match="not logged in"):
        preflight_subscription()


@needs_claude
@pytest.mark.parametrize("role", ["implement", "review", "text"])
def test_claude_accepts_the_arguments_of_every_call(
    tmp_path: Path, no_credentials: None, role: str
) -> None:
    """The call fails for want of a login, not on its command line."""
    adapter = ClaudeCodeAdapter(
        project_root=tmp_path, implement_model="sonnet", review_model="sonnet", subscription=True
    )
    calls = {
        "implement": lambda: adapter.run(tmp_path, "say hello", Sandbox(root=tmp_path)),
        "review": lambda: adapter.inspect("say hello"),
        "text": lambda: ClaudeCodeTextAdapter("sonnet").generate("say hello", {}),
    }

    with pytest.raises(AdapterError, match=r"(?i)log ?in"):
        calls[role]()


# -- the editor ------------------------------------------------------------------


def _stand_in_editor(directory: Path) -> Path:
    """A launcher script like `code.cmd`: it appends its first argument (to
    show that arguments arrive) to the file named last."""
    directory.mkdir(parents=True)
    program = directory / "editor.py"
    program.write_text(
        "import pathlib, sys\n"
        "path = pathlib.Path(sys.argv[-1])\n"
        "text = path.read_text(encoding='utf-8')\n"
        "path.write_text(text + sys.argv[1] + ' \\u00e4', encoding='utf-8')\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        launcher = directory / "standin.cmd"
        launcher.write_text(f'@"{sys.executable}" "%~dp0editor.py" %*\n', encoding="utf-8")
    else:
        launcher = directory / "standin"
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(program))} "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)
    return launcher


def test_an_editor_given_by_a_path_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = _stand_in_editor(tmp_path / "Program Files")
    monkeypatch.setenv("VISUAL", f'"{launcher}" --wait')

    assert edit_text("before\n") == "before\n--wait \u00e4"


def test_an_editor_given_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = _stand_in_editor(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{launcher.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "standin --wait")

    assert edit_text("before\n") == "before\n--wait \u00e4"
