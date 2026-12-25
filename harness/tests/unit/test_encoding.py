"""PBH-61: other programs are read and written as UTF-8, whatever the system
encoding is."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness import editor, processes
from harness.workspace import Workspace

posix = pytest.mark.skipif(os.name == "nt", reason="uses a script as the stand-in program")
TEXT = "Grüße → „ok“"
NAME = "Übersicht.txt"

# answers as `claude` and as `docker`, with one byte that is not UTF-8
STAND_IN = """#!{python}
import json, sys
sent = sys.stdin.buffer.read().decode("utf-8")
if sys.argv[0].endswith("docker"):
    sys.stdout.buffer.write("{text}".encode() + b" \\xff")
elif "--version" in sys.argv:
    print("2.1.5 — ü")
elif "status" in sys.argv:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "orgName": "{text}"}},
                     ensure_ascii=False))
else:
    print(json.dumps({{"is_error": False, "result": sent + " {text}", "usage": {{}}}},
                     ensure_ascii=False))
"""

CALLS = """
import locale, sys
from pathlib import Path
from harness.adapters.claude_cli import preflight_subscription
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.sandbox import Sandbox
from harness.workspace import Session, Workspace

assert "utf" not in locale.getpreferredencoding(False).lower()
root, repo = Path(sys.argv[1]), Path(sys.argv[2])
text = "{text}"  # escaped: the script itself is ASCII
assert preflight_subscription().auth_method == "claude.ai"
reply = ClaudeCodeTextAdapter("m").generate(text, {{}}).text
assert text in reply and reply.endswith(text), ascii(reply)
agent = ClaudeCodeAdapter(project_root=root, implement_model="m", review_model="m")
assert agent.run(root, text, Sandbox(root=root)).summary == text + " " + text
assert Sandbox(root=root).run(["x"]).stdout == text + " \\ufffd"
merge = Session(unit_id="m", path=repo, branch="harness/merge", base_commit="")
workspace = Workspace(repo)
conflicts = workspace.start_merge(merge, "other")
assert conflicts == ["{name}"], ascii(conflicts)
assert workspace.leftover_markers(merge, conflicts) == conflicts
workspace.git("merge", "--abort")
assert workspace.restore(merge, workspace.git("rev-parse", "other")) is False
"""


def _conflicting_repo(repo: Path) -> None:
    repo.mkdir()
    workspace = Workspace(repo)
    workspace.git("init", "-q", "-b", "main")
    for branch, content in (("main", "base"), ("other", "theirs"), ("main", "ours")):
        if branch == "other":
            workspace.git("checkout", "-q", "-b", "other")
        elif content == "ours":
            workspace.git("checkout", "-q", "main")
        (repo / NAME).write_text(content, encoding="utf-8")
        workspace.git("add", "-A")
        workspace.git("commit", "-q", "-m", content)


@posix
def test_all_calls_work_with_a_system_encoding_of_ascii(tmp_path: Path) -> None:
    bin_dir, root, repo = tmp_path / "bin", tmp_path / "project", tmp_path / "repo"
    bin_dir.mkdir()
    root.mkdir()
    for name in ("claude", "docker"):
        stand_in = bin_dir / name
        stand_in.write_text(STAND_IN.format(python=sys.executable, text=TEXT), encoding="utf-8")
        stand_in.chmod(0o755)
    _conflicting_repo(repo)
    escaped = {
        key: value.encode("unicode_escape").decode("ascii")
        for key, value in (("text", TEXT), ("name", NAME))
    }
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "LC_ALL": "POSIX",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONIOENCODING": "utf-8",
    }

    done = subprocess.run(
        [sys.executable, "-c", CALLS.format(**escaped), str(root), str(repo)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert done.returncode == 0, done.stderr


def _cmd_launcher(name: str) -> str:
    return f"/npm/{name}.cmd"


def test_on_windows_a_cmd_launcher_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processes.sys, "platform", "win32")
    monkeypatch.setattr(processes.shutil, "which", _cmd_launcher)

    assert processes.resolved(["claude", "-p"]) == ["/npm/claude.cmd", "-p"]


def test_on_windows_the_editor_path_keeps_its_backslashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def keep(command: list[str]) -> list[str]:
        return command

    monkeypatch.setattr(editor.sys, "platform", "win32")
    monkeypatch.setattr(editor, "resolved", keep)

    command = editor.editor_command('"C:\\Program Files\\ed.exe" -w')

    assert command == ["C:\\Program Files\\ed.exe", "-w"]


@pytest.mark.parametrize("argument", ["Read(a&calc)", "Read(%TEMP%/x)", 'say "x"', "a^b"])
def test_on_windows_a_batch_launcher_gets_nothing_cmd_would_interpret(
    monkeypatch: pytest.MonkeyPatch, argument: str
) -> None:
    monkeypatch.setattr(processes.sys, "platform", "win32")
    monkeypatch.setattr(processes.shutil, "which", _cmd_launcher)

    with pytest.raises(OSError, match="cannot safely be given"):
        processes.resolved(["claude", argument])
    assert processes.resolved(["claude", "", "Bash(curl * | sh)", "Read(./a),Glob"])[1] == ""


def test_on_windows_a_launcher_in_the_current_directory_is_not_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def planted(_name: str) -> str:
        return str(tmp_path / "claude.cmd")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(processes.sys, "platform", "win32")
    monkeypatch.setattr(processes.shutil, "which", planted)

    with pytest.raises(OSError, match="current directory"):
        processes.resolved(["claude"])


@posix
def test_the_current_directory_is_also_recognised_through_a_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real, target_is_directory=True)

    def planted(_name: str) -> str:
        return str(link / "claude.cmd")

    monkeypatch.setattr(processes.sys, "platform", "win32")
    monkeypatch.setattr(processes.shutil, "which", planted)
    monkeypatch.setattr(processes.Path, "cwd", lambda: link)

    with pytest.raises(OSError, match="current directory"):
        processes.resolved(["claude"])
