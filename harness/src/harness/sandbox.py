"""File confinement + container code-execution (concept §12). Two distinct
guarantees: (1) the agent may only read/write inside the project root, and
(2) untrusted generated code runs inside a container, bind-mounted to the
project root, offline by default.

Network access is all or nothing (PBH-63): `offline` -> `--network none`,
`full` -> Docker's default bridge network. Limiting it to certain addresses is
a concept §20 open item.

Two network policies (T-740): test commands run with the instance policy
(`network`, offline by default); the coding agent runs with `agent_network`
(full access by default, as it needs its API), through `run_agent`, when it is opted in to
run inside the container. The agent's credential reaches the container by
name only (`docker run -e KEY`): Docker reads the value from the host
environment, so it never appears in the argv, a log line or an error message.
"""

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness.core.errors import SandboxError, SandboxSetupError
from harness.processes import ProcessStopped, run_process

# `docker run` exit codes that do not come from the command: 125 = Docker
# itself failed, 126 = the command cannot be run, 127 = the command is missing.
_SETUP_EXIT_CODES = {
    125: "Docker could not start the container",
    126: "a command cannot be run in the container",
    127: "a command is missing in the container",
}
# 126/127 can also come from inside a test run (a script calling something the
# code under test has not provided yet); only Docker's own report, about the
# command it was asked to start, is a setup problem.
# the exit code reported for a command that was stopped at its time limit
TIMEOUT_EXIT_CODE = 124
_DOCKER_REPORT = "docker: Error response"
# What the docker client prints when it cannot reach the daemon; some versions
# exit with 1 then, like a failing test.
_DAEMON_MESSAGES = ("failed to connect to the docker API", "Cannot connect to the Docker daemon")
_PROBE_TIMEOUT_S = 60.0


NetworkAccess = Literal["offline", "full"]

# Built locally from docker/devcontainer/Dockerfile. `.invalid` is reserved
# (RFC 2606), so no public registry can ever serve this name (PBH-72).
DEFAULT_IMAGE = "harness.invalid/devcontainer:latest"
# the earlier default: a Docker Hub name somebody else owns
_OLD_IMAGE = "harness/devcontainer"
_DOCKER_HUB = ("docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com")
DEFAULT_IMAGE_BUILD = f"docker build -t {DEFAULT_IMAGE} harness/docker/devcontainer"


def _is_default_image(image: str) -> bool:
    """Whether `image` names the default image, with or without its tag."""
    return image in (DEFAULT_IMAGE, DEFAULT_IMAGE.removesuffix(":latest"))


def _refuse_old_image(image: str) -> None:
    """Under the old name somebody else's image could be fetched and run with
    the project mounted: it is not used in any spelling."""
    name = image.split("@")[0]
    registry, _, rest = name.partition("/")
    # Docker Hub answers to several names, also with a port and in any case
    if registry.lower().split(":")[0] in _DOCKER_HUB:
        name = rest
    if name.split(":")[0] != _OLD_IMAGE:
        return
    raise SandboxSetupError(
        f"the container image {image} is no longer used: the name {_OLD_IMAGE} belongs to "
        "somebody else on Docker Hub. In harness.config.yaml, set\n"
        f"  sandbox.container_image: {DEFAULT_IMAGE}\n"
        f"and build it in the harness repository:\n  {DEFAULT_IMAGE_BUILD}\n"
        "If you built the old image yourself, this is enough:\n"
        f"  docker tag {_OLD_IMAGE}:latest {DEFAULT_IMAGE}\n"
        f"An image of your own that starts `FROM {_OLD_IMAGE}` needs the new name there too."
    )


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str


class Sandbox:
    """Confines file access to `root` and runs commands for that root inside
    a container per `config.sandbox` (file_confinement/code_execution/
    network/container_image)."""

    def __init__(
        self,
        *,
        root: Path,
        network: NetworkAccess = "offline",
        container_image: str = DEFAULT_IMAGE,
        ephemeral: bool = True,
        mount_path: str = "/workspace",
        default_timeout_s: float = 1800.0,
        agent_network: NetworkAccess = "full",
        run_as_host_user: bool = True,
        read_only: Sequence[Path] = (),
    ) -> None:
        self._root = root.resolve()
        # further host directories, mounted at their own path (PBH-58)
        self._read_only = tuple(read_only)
        self._network: NetworkAccess = network
        self._agent_network: NetworkAccess = agent_network
        self._container_image = container_image
        self._ephemeral = ephemeral
        self._mount_path = mount_path
        self._default_timeout_s = default_timeout_s
        self._run_as_host_user = run_as_host_user

    @property
    def root(self) -> Path:
        return self._root

    def for_root(self, root: Path, *, read_only: Sequence[Path] = ()) -> "Sandbox":
        """The same policy (network, image, timeouts) rooted at another
        directory — e.g. one git worktree per parallel session (PBH-6). The
        new sandbox confines files to `root`; besides it, only the `read_only`
        paths are mounted."""
        return Sandbox(
            root=root,
            network=self._network,
            container_image=self._container_image,
            ephemeral=self._ephemeral,
            mount_path=self._mount_path,
            default_timeout_s=self._default_timeout_s,
            agent_network=self._agent_network,
            run_as_host_user=self._run_as_host_user,
            read_only=read_only,
        )

    @property
    def mount_path(self) -> str:
        return self._mount_path

    @property
    def agent_network(self) -> NetworkAccess:
        return self._agent_network

    def confine(self, path: Path) -> Path:
        """Resolve `path` and reject it with `SandboxError` if it falls
        outside the project root (file confinement)."""
        resolved = path.resolve()
        if resolved != self._root and self._root not in resolved.parents:
            raise SandboxError(f"path {resolved} is outside the confined root {self._root}")
        return resolved

    def preflight(self) -> None:
        """Check, before any paid call, that Docker runs and the configured
        image is available (pulling it if it is not local yet). Raises
        `SandboxSetupError` with what to do (PBH-40)."""
        info = self._docker(["info", "--format", "{{json .SecurityOptions}}"], _PROBE_TIMEOUT_S)
        if info.exit_code != 0:  # a `docker` without that field, e.g. a podman shim
            info = self._docker(["info"], _PROBE_TIMEOUT_S)
        if info.exit_code != 0:
            raise SandboxSetupError(
                f"Docker is not running or not reachable. Start Docker and try again.\n"
                f"{info.stderr.strip()[-500:]}"
            )
        if self._run_as_host_user and "rootless" in info.stdout:
            raise SandboxSetupError(
                "Docker runs rootless, where the container's own user already is you. "
                "Set sandbox.user: image in harness.config.yaml."
            )
        image = self._container_image
        _refuse_old_image(image)
        if self._docker(["image", "inspect", image], _PROBE_TIMEOUT_S).exit_code == 0:
            return
        if _is_default_image(image):
            raise SandboxSetupError(
                f"the default container image {image} has not been built. In the harness "
                f"repository, run:\n  {DEFAULT_IMAGE_BUILD}\n"
                "or set sandbox.container_image in harness.config.yaml."
            )
        pulled = self._docker(["pull", image], self._default_timeout_s)
        if pulled.exit_code != 0:
            raise SandboxSetupError(
                f"the container image {image} is not available. Build or pull it, or set "
                f"sandbox.container_image in harness.config.yaml.\n{pulled.stderr.strip()[-500:]}"
            )

    def _docker(self, args: list[str], timeout_s: float) -> CommandResult:
        """A docker management command (not a `run`)."""
        try:
            completed = run_process(["docker", *args], timeout=timeout_s)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxSetupError(
                f"Docker cannot be used (`docker {args[0]}` failed): {exc}. "
                "Install and start Docker, then try again."
            ) from exc
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)

    def build_docker_command(
        self,
        command: list[str],
        *,
        network: NetworkAccess | None = None,
        env: list[str] | None = None,
        stdin: bool = False,
    ) -> list[str]:
        """Construct (without executing) the `docker run` invocation for
        `command`, scoped to this sandbox's root and image. `network`
        overrides the instance policy for this invocation; `env` names host
        environment variables to pass through (`-e KEY`, value taken from the
        host environment by Docker — never placed in the argv). `stdin` keeps
        the container's standard input open (`-i`)."""
        _refuse_old_image(self._container_image)
        effective_network = self._network if network is None else network
        docker_command = ["docker", "run"]
        if stdin:
            docker_command.append("-i")
        if self._ephemeral:
            docker_command.append("--rm")
        if _is_default_image(self._container_image):
            docker_command += ["--pull", "never"]
        if self._run_as_host_user and hasattr(os, "getuid"):
            # PBH-41: files written to the bind mount belong to the user, not
            # to root. That user has no home in the image.
            docker_command += ["--user", f"{os.getuid()}:{os.getgid()}", "--env=HOME=/tmp"]
            # without a passwd entry, `getpass.getuser()` needs these
            docker_command += ["--env=USER=harness", "--env=LOGNAME=harness"]

        docker_command += ["-v", f"{self._root}:{self._mount_path}"]
        for path in self._read_only:
            # under the mount path it would cover the root's own content
            if path.is_relative_to(self._mount_path):
                continue
            docker_command += ["-v", f"{path}:{path}:ro"]
        docker_command += ["-w", self._mount_path]

        if effective_network == "offline":
            docker_command += ["--network", "none"]

        for name in env or []:
            docker_command += ["-e", name]

        docker_command.append(self._container_image)
        docker_command += command
        return docker_command

    def run(self, command: list[str], *, timeout_s: float | None = None) -> CommandResult:
        """Run `command` inside the configured container. `timeout_s`
        (default: `default_timeout_s`) bounds how long an unattended run can
        be blocked by one hung command (T-380); on expiry the container is
        removed and the result fails with `TIMEOUT_EXIT_CODE` and a reason."""
        return self._execute(self.build_docker_command(command), command, timeout_s)

    def run_agent(
        self, argv: list[str], *, env: list[str] | None = None, timeout_s: float | None = None
    ) -> CommandResult:
        """Run the coding agent's own process inside the container with the
        `agent_network` policy and the named environment variables passed
        through (T-740). Test-execution commands never use this path."""
        docker_command = self.build_docker_command(argv, network=self._agent_network, env=env)
        return self._execute(docker_command, argv, timeout_s)

    def _execute(
        self, docker_command: list[str], command: list[str], timeout_s: float | None
    ) -> CommandResult:
        effective_timeout = timeout_s if timeout_s is not None else self._default_timeout_s
        try:
            completed = run_process(docker_command, timeout=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            # PBH-55: a failed check with a reason, not the end of the run
            partial = f"{exc.stderr or ''}".strip()
            reason = (
                f"the command {' '.join(command)} timed out after {effective_timeout}s "
                "and was stopped"
            )
            return CommandResult(
                exit_code=TIMEOUT_EXIT_CODE,
                stdout=f"{exc.output or ''}",
                stderr=f"{partial}\n{reason}".lstrip(),
            )
        except ProcessStopped as exc:
            raise SandboxError(f"sandboxed command {command} was stopped") from exc
        except OSError as exc:
            raise SandboxSetupError(f"failed to run sandboxed command via Docker: {exc}") from exc

        self.check_setup(command, completed.returncode, completed.stderr)
        return CommandResult(
            exit_code=completed.returncode, stdout=completed.stdout, stderr=completed.stderr
        )

    def check_setup(self, command: list[str], exit_code: int, stderr: str) -> None:
        """Raise `SandboxSetupError` if the outcome of a `docker run` of
        `command` says that the container could not run it at all (PBH-40)."""
        shown = command[0] if command else "(empty)"
        problem = _SETUP_EXIT_CODES.get(exit_code)
        if exit_code in (126, 127) and _DOCKER_REPORT not in stderr:
            problem = None
        if exit_code == 1 and "-m" in command[:-1]:
            # `python -m pytest` without pytest in the image exits 1
            module = command[command.index("-m") + 1]
            if f"No module named {module}" in stderr:
                problem = f"the module {module} is missing in the container"
        if (
            problem is None
            and exit_code != 0
            and any(message in stderr for message in _DAEMON_MESSAGES)
            # the command's own output may quote such a message, so ask Docker
            and self._docker(["info"], _PROBE_TIMEOUT_S).exit_code != 0
        ):
            problem = "Docker is not running or not reachable"
        if problem is not None:
            raise SandboxSetupError(
                f"{problem} (`{shown}`, exit code {exit_code}). This is a setup problem, "
                f"not a test failure.\n{stderr.strip()[-1000:]}"
            )
