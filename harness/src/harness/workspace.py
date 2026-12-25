"""Workspace isolation for parallel implementation (PBH-6, PBH-2).

Parallel sessions must not write into the same directory. The project root is
a git repository whose checked-out branch is the *integration branch*
(`harness/integration`); every parallel session works in its own git worktree
on its own branch (`harness/unit-<id>`), created from the integration commit
current at dispatch time. Finished units are merged back by `integrate`
(PBH-9). The harness's own bookkeeping (`journal/`) is never versioned: it is
written only at the project root, under a lock (PBH-7).

Requires the `git` binary. Sequential mode never touches this module.
"""

import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from harness.core.errors import HarnessError

INTEGRATION_BRANCH = "harness/integration"
UNIT_BRANCH_PREFIX = "harness/unit-"
ESCALATED_BRANCH_PREFIX = "harness/escalated-"
_EXCLUDED = (
    "journal/",
    "__pycache__/",
    ".venv/",
    "node_modules/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
)
_GIT_IDENTITY = ("-c", "user.name=harness", "-c", "user.email=harness@localhost")


class WorkspaceError(HarnessError):
    """A git operation of the workspace manager failed."""


def unit_slug(unit_id: str) -> str:
    """A filesystem- and branch-safe name for a unit id (`E01::close` -> `E01--close`)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "--", unit_id).strip("-")


@dataclass(frozen=True)
class Session:
    """One parallel session's isolated workspace."""

    unit_id: str
    path: Path
    branch: str
    base_commit: str


class Workspace:
    """Git plumbing for the integration branch and per-unit worktrees."""

    def __init__(
        self,
        root: Path,
        *,
        worktrees_dir: Path | None = None,
        link_paths: Sequence[str] = (),
    ) -> None:
        self.root = root.resolve()
        # untracked paths (dependency environments) symlinked into each worktree
        self.link_paths = tuple(link_paths)
        # outside the project root, so snapshots and the root's own git
        # status never see the worktrees
        self.worktrees_dir = (
            worktrees_dir.resolve()
            if worktrees_dir is not None
            else self.root.parent / f".{self.root.name}-harness-worktrees"
        )

    # -- git helpers ---------------------------------------------------------

    def git(
        self, *args: str, cwd: Path | None = None, check: bool = True, strip: bool = True
    ) -> str:
        completed = subprocess.run(  # noqa: S603 -- fixed argv, never a shell string
            ["git", *_GIT_IDENTITY, *args],
            cwd=cwd or self.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if check and completed.returncode != 0:
            raise WorkspaceError(
                f"git {' '.join(args)} failed ({completed.returncode}): "
                f"{(completed.stderr or completed.stdout).strip()}"
            )
        if not check:
            return completed.stdout + completed.stderr
        return completed.stdout.strip() if strip else completed.stdout

    def _git_ok(self, *args: str, cwd: Path | None = None) -> bool:
        return (
            subprocess.run(  # noqa: S603
                ["git", *_GIT_IDENTITY, *args],
                cwd=cwd or self.root,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            ).returncode
            == 0
        )

    def head(self, cwd: Path | None = None) -> str:
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def is_repo(self) -> bool:
        return (self.root / ".git").exists()

    # -- integration branch --------------------------------------------------

    def ensure_repo(self) -> str:
        """Make the project root a git repo on the integration branch with a
        baseline commit of everything but `journal/`; return the integration
        HEAD. Idempotent. An existing repository is kept: the integration
        branch is created from its HEAD and checked out."""
        if not self.is_repo():
            self.git("init", "-q")
        exclude = self.root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        present = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        # no trailing slash for linked paths: a directory pattern does not match a symlink
        wanted = [*_EXCLUDED, *self.link_paths]
        missing = [line for line in wanted if line not in present]
        if missing:
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write("".join(f"{line}\n" for line in missing))
        has_commits = self._git_ok("rev-parse", "--verify", "-q", "HEAD")
        if self.current_branch() != INTEGRATION_BRANCH:
            if self._git_ok("rev-parse", "--verify", "-q", INTEGRATION_BRANCH):
                self.git("checkout", "-q", INTEGRATION_BRANCH)
            elif has_commits:
                self.git("checkout", "-q", "-b", INTEGRATION_BRANCH)
            else:
                self.git("checkout", "-q", "--orphan", INTEGRATION_BRANCH)
        return self.commit_root("harness: baseline for parallel implementation")

    def current_branch(self) -> str:
        return self.git("symbolic-ref", "--short", "-q", "HEAD", check=False).strip()

    def commit_root(self, message: str) -> str:
        """Commit pending changes at the project root (barrier units' output,
        activated acceptance tests, the baseline); no-op if clean. Returns HEAD."""
        return self._commit(self.root, message)

    def _commit(self, cwd: Path, message: str) -> str:
        self.git("add", "-A", cwd=cwd)
        dirty = self.git("status", "--porcelain", cwd=cwd)
        has_head = self._git_ok("rev-parse", "--verify", "-q", "HEAD", cwd=cwd)
        if dirty or not has_head:
            self.git("commit", "-q", "--allow-empty", "-m", message, cwd=cwd)
        return self.head(cwd)

    # -- sessions ------------------------------------------------------------

    def create_session(self, unit_id: str) -> Session:
        """A fresh worktree + branch for `unit_id`, based on the current
        integration HEAD. Stale state from an earlier attempt is replaced."""
        slug = unit_slug(unit_id)
        path = self.worktrees_dir / slug
        branch = f"{UNIT_BRANCH_PREFIX}{slug}"
        self._discard(path, branch)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        base = self.head()
        self.git("worktree", "add", "-q", "-b", branch, str(path), base)
        self._link_paths(path)
        return Session(unit_id=unit_id, path=path, branch=branch, base_commit=base)

    def _link_paths(self, worktree: Path) -> None:
        """Symlink the configured untracked paths (e.g. `.venv`) from the project
        root into a fresh worktree. Missing sources and paths that the worktree
        already has (tracked content) are left alone."""
        for entry in self.link_paths:
            source = self.root / entry
            target = worktree / entry
            if not source.exists() or target.exists() or target.is_symlink():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source, target_is_directory=source.is_dir())

    def commit_session(self, session: Session, message: str) -> str:
        """Commit the session's work on its branch; returns its HEAD."""
        return self._commit(session.path, message)

    def remove_session(self, session: Session) -> None:
        self._discard(session.path, session.branch)

    def preserve_branch(self, session: Session) -> str:
        """Remove the session's worktree but keep its work under
        `harness/escalated-<slug>`, which `cleanup_stale` never deletes — so
        a user can still merge an escalated unit by hand. Returns the name."""
        kept = f"{ESCALATED_BRANCH_PREFIX}{unit_slug(session.unit_id)}"
        if session.path.exists():
            self.git("worktree", "remove", "--force", str(session.path), check=False)
            self.git("worktree", "prune", check=False)
            if session.path.exists():
                _rmtree(session.path)
        self.git("branch", "-M", session.branch, kept)
        return kept

    def restore(self, session: Session, commit: str) -> bool:
        """Bring an escalated unit's kept work into its fresh session. `False`
        if the commit is gone or no longer merges."""
        if not self._git_ok("rev-parse", "--verify", "-q", f"{commit}^{{commit}}"):
            return False
        if self._git_ok("merge", "--no-edit", "-q", commit, cwd=session.path):
            return True
        self._git_ok("merge", "--abort", cwd=session.path)
        return False

    def delete_branch(self, branch: str) -> None:
        if self._git_ok("rev-parse", "--verify", "-q", branch):
            self.git("branch", "-D", branch)

    def _discard(self, path: Path, branch: str) -> None:
        if path.exists():
            self.git("worktree", "remove", "--force", str(path), check=False)
        self.git("worktree", "prune", check=False)
        if path.exists():  # not a registered worktree any more, plain leftover
            _rmtree(path)
        if self._git_ok("rev-parse", "--verify", "-q", branch):
            self.git("branch", "-D", branch)

    # -- merging -------------------------------------------------------------

    def start_merge(self, merge_session: Session, unit_branch: str) -> list[str]:
        """Merge `unit_branch` into the (integration-based) merge worktree
        without committing; returns the conflicted paths (empty = clean). The
        project root and the integration branch are not touched."""
        completed = subprocess.run(  # noqa: S603
            [
                "git",
                *_GIT_IDENTITY,
                "merge",
                "--no-commit",
                "--no-ff",
                "-q",
                unit_branch,
            ],
            cwd=merge_session.path,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        conflicts = self.conflicted_files(merge_session)
        if completed.returncode != 0 and not conflicts:
            raise WorkspaceError(
                f"git merge {unit_branch} failed: {(completed.stderr or completed.stdout).strip()}"
            )
        return conflicts

    def conflicted_files(self, session: Session) -> list[str]:
        # -z: otherwise git quotes names with special characters
        out = self.git(
            "diff", "--name-only", "-z", "--diff-filter=U", cwd=session.path, strip=False
        )
        return sorted(name for name in out.split("\0") if name)

    def leftover_markers(self, session: Session, paths: list[str]) -> list[str]:
        """Of `paths`, those still containing conflict markers."""
        bad: list[str] = []
        for rel in paths:
            # git's names are UTF-8, whatever the filesystem encoding is called
            file = session.path / os.fsdecode(rel.encode("utf-8"))
            if not file.is_file():
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            if any(
                line.startswith(("<<<<<<< ", ">>>>>>> ")) or line == "======="
                for line in text.splitlines()
            ):
                bad.append(rel)
        return bad

    def commit_merge(self, merge_session: Session, message: str) -> str:
        """Conclude the merge in the merge worktree (`git add -A`, commit)."""
        return self._commit(merge_session.path, message)

    def fast_forward_integration(self, merge_session: Session) -> str:
        """Advance the integration branch (checked out at the project root)
        to the merge worktree's commit. Only a fast-forward is allowed: the
        merge was built on the current integration HEAD, and merges are
        serialised, so anything else is a bug and raises `WorkspaceError`."""
        self.git("merge", "--ff-only", "-q", merge_session.branch)
        return self.head()

    def cleanup_stale(self) -> list[str]:
        """Remove every leftover session worktree and unit branch (after a
        crash or on resume): merged units are already in the integration
        branch, unmerged ones are started again. Returns the removed branches."""
        if not self.is_repo():
            return []
        self.git("worktree", "prune", check=False)
        if self.worktrees_dir.is_dir():
            for entry in sorted(self.worktrees_dir.iterdir()):
                self.git("worktree", "remove", "--force", str(entry), check=False)
                if entry.exists():
                    _rmtree(entry)
        self.git("worktree", "prune", check=False)
        removed: list[str] = []
        listing = self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/harness/")
        for branch in listing.splitlines():
            if branch.startswith(UNIT_BRANCH_PREFIX):
                self.git("branch", "-D", branch)
                removed.append(branch)
        return removed


def _rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)
