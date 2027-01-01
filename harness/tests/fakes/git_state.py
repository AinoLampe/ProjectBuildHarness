"""What a test reads from the repository and the journal of a project (PBH-96)."""

import subprocess

from harness.folder import ProjectFolder
from harness.journal import (
    read_progress,
)


def merged_files(folder: ProjectFolder) -> set[str]:
    return set(
        subprocess.run(
            ["git", "ls-files"], cwd=folder.root, capture_output=True, text=True, check=True
        ).stdout.split()
    )


def progress_tickets(folder: ProjectFolder) -> list[str]:
    return [e.ticket for e in read_progress(folder)]
