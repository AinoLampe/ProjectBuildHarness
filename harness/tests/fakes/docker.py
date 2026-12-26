"""Whether tests that start real containers can run here."""

import shutil
import subprocess


def linux_docker() -> bool:
    """A running Docker daemon for Linux containers. Docker on a GitHub Windows
    runner runs Windows containers, which cannot run the Linux images."""
    if shutil.which("docker") is None:
        return False
    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.OSType}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return info.returncode == 0 and info.stdout.strip() == "linux"
