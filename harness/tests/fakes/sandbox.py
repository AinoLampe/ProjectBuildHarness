"""The sandbox double of the tests (PBH-96). It confines files like the real
sandbox, but no command ever touches docker."""

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path

from harness.sandbox import CommandResult, Sandbox


class ScriptedSandbox(Sandbox):
    """Records every command; everything is green unless told otherwise:

    * `exit_codes`: the exit code of a tool, by the name of the command;
    * `red_pytest_runs`: the first N `pytest` runs fail;
    * `red_e2e_runs`: the first N `pytest tests/e2e/...` runs fail;
    * `red_pending_tests`: a pytest run of an epic's pending acceptance tests
      fails (the expected red baseline).
    """

    def __init__(
        self,
        root: Path,
        exit_codes: Mapping[str, int] | None = None,
        *,
        red_pytest_runs: int = 0,
        red_e2e_runs: int = 0,
        red_pending_tests: bool = False,
    ) -> None:
        super().__init__(root=root)
        self.commands: list[list[str]] = []
        self.exit_codes = exit_codes or {}
        # how many runs are still to fail; shared with the copies of `for_root`
        self._red = {"pytest": red_pytest_runs, "e2e": red_e2e_runs}
        self.red_pending_tests = red_pending_tests

    @property
    def red_e2e_runs(self) -> int:
        return self._red["e2e"]

    @red_e2e_runs.setter
    def red_e2e_runs(self, runs: int) -> None:
        self._red["e2e"] = runs

    def for_root(self, root: Path, *, read_only: Sequence[Path] = ()) -> "ScriptedSandbox":
        other = copy.copy(self)  # shares the script and the list of commands
        other._root = root.resolve()
        return other

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        self.commands.append(command)
        tool = command[0]
        if tool == "pytest":
            if self._red["pytest"] > 0:
                self._red["pytest"] -= 1
                return CommandResult(exit_code=1, stdout="1 failed", stderr="")
            path = command[1] if len(command) == 2 else ""
            if path.startswith("spec/tickets/epics/") and self.red_pending_tests:
                return CommandResult(exit_code=1, stdout="1 failed (expected)", stderr="")
            if path.startswith("tests/e2e/") and self._red["e2e"] > 0:
                self._red["e2e"] -= 1
                return CommandResult(exit_code=1, stdout="e2e failed", stderr="")
        return CommandResult(exit_code=self.exit_codes.get(tool, 0), stdout=f"{tool} ok", stderr="")


def epic_sandbox(
    root: Path, *, red_e2e_runs: int = 0, green_baseline: bool = False
) -> ScriptedSandbox:
    """The sandbox of an epic gate: pending acceptance tests are red unless
    `green_baseline`."""
    return ScriptedSandbox(root, red_e2e_runs=red_e2e_runs, red_pending_tests=not green_baseline)
