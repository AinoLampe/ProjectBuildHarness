"""Workspace isolation for parallel implementation (PBH-6, PBH-2).

Parallel sessions must not write into the same directory. The project root is
a git repository whose checked-out branch is the *integration branch*
(`harness/integration`); every parallel session works in its own git worktree
on its own branch (`harness/unit-<id>`), created from the integration commit
current at dispatch time. Finished units are merged back by `integrate`
(PBH-9). The harness's own bookkeeping (`journal/`) is never versioned: it is
written only at the project root, under a lock (PBH-7).

Requires the `git` binary. A sequential run only asks it about work held back for merging.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from harness.core.errors import HarnessError
from harness.tree import is_harness_spec_entry

INTEGRATION_BRANCH = "harness/integration"
UNIT_BRANCH_PREFIX = "harness/unit-"
ESCALATED_BRANCH_PREFIX = "harness/escalated-"
PENDING_BRANCH_PREFIX = "harness/pending-"
# finished work nobody will merge any more; never deleted (PBH-69)
HELD_BACK_BRANCH_PREFIX = "harness/held-back-"
_EXCLUDED = (
    "journal/",
    "__pycache__/",
    ".venv/",
    "node_modules/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
)
# what the harness writes itself; not the user's unfinished work (PBH-59)
_HARNESS_DIRS = re.compile(r"(journal|tests/e2e/E\d{2})/")
_HARNESS_FILES = ("harness.config.yaml", "requirements.md", "instructions.md", "tickets.zip")
_SECRET_NAMES = frozenset(
    {
        ".netrc",
        ".pypirc",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
_SECRET_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".keystore")
_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_GIT_IDENTITY = ("-c", "user.name=harness", "-c", "user.email=harness@localhost")


class WorkspaceError(HarnessError):
    """A git operation of the workspace manager failed."""


class ProjectNotReady(WorkspaceError):
    """The project is in a state parallel mode must not change."""


def is_secret(path: str) -> bool:
    """A typical secret file; the harness never commits one."""
    name = path.rsplit("/", 1)[-1].lower()
    if name.endswith(_EXAMPLE_SUFFIXES):
        return False
    return name in _SECRET_NAMES or name.startswith(".env.") or name.endswith(_SECRET_SUFFIXES)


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
        notify: Callable[[str], None] | None = None,
        input_files: Sequence[Path] = (),
    ) -> None:
        self.root = root.resolve()
        # untracked paths (dependency environments) symlinked into each worktree
        self.link_paths = tuple(link_paths)
        # things the user has to know about; `notify` gets each when it happens
        self.notices: list[str] = []
        self._notify = notify
        self._named_secrets: set[str] = set()
        # further files the user hands to the harness, e.g. a concept draft
        self._input_files = tuple(path.resolve() for path in input_files)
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

    def check_ready(self) -> None:
        """What `ensure_repo` would refuse, without changing anything: raises
        `ProjectNotReady` for uncommitted work on a branch of the user."""
        if self.is_repo() and self.current_branch() != INTEGRATION_BRANCH:
            self._refuse_uncommitted_work()

    def ensure_repo(self) -> str:
        """Make the project root a git repo on the integration branch with a
        baseline commit of everything but `journal/` and secret files; return
        the integration HEAD. Idempotent. An existing repository is kept: the
        integration branch is created from its HEAD and checked out. Raises
        `ProjectNotReady`, before committing, if it has uncommitted work."""
        existed = self.is_repo()
        if not existed:
            self.git("init", "-q")
        # not always `.git/info/exclude`: in a git worktree `.git` is a file
        exclude = self.root / self.git("rev-parse", "--git-path", "info/exclude")
        exclude.parent.mkdir(parents=True, exist_ok=True)
        present = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        # no trailing slash for linked paths: a directory pattern does not match a symlink
        wanted = [*_EXCLUDED, *self.link_paths]
        missing = [line for line in wanted if line not in present]
        if missing:
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write("".join(f"{line}\n" for line in missing))
        previous = self.current_branch()
        has_commits = self._git_ok("rev-parse", "--verify", "-q", "HEAD")
        switching = previous != INTEGRATION_BRANCH
        if switching and existed:
            self._refuse_uncommitted_work()
        self._note_secrets()
        if switching:
            previous = previous or (self.head() if has_commits else "")  # a detached HEAD
            try:
                if self._git_ok("rev-parse", "--verify", "-q", INTEGRATION_BRANCH):
                    self.git("checkout", "-q", INTEGRATION_BRANCH)
                elif has_commits:
                    self.git("checkout", "-q", "-b", INTEGRATION_BRANCH)
                else:
                    self.git("checkout", "-q", "--orphan", INTEGRATION_BRANCH)
            except WorkspaceError as exc:
                raise ProjectNotReady(
                    f"cannot switch to the branch {INTEGRATION_BRANCH}; it may be checked out "
                    f"in another git worktree: {exc}"
                ) from exc
            if has_commits:
                self._tell(
                    f"the project is now on the branch {INTEGRATION_BRANCH}, where the "
                    f"harness commits its work. Back to yours: `git checkout {previous}`; "
                    f"to take over the result there: `git merge {INTEGRATION_BRANCH}`."
                )
            else:
                self._tell(
                    f"the project is a git repository on the branch {INTEGRATION_BRANCH}, "
                    "where the harness commits its work."
                )
        return self.commit_root("harness: baseline for parallel implementation")

    def _refuse_uncommitted_work(self) -> None:
        out = self.git("status", "--porcelain", "-z", "--untracked-files=all", strip=False)
        entries = iter(entry for entry in out.split("\0") if entry)
        changed: list[str] = []
        for entry in entries:
            status, path = entry[:2], entry[3:]
            if "R" in status or "C" in status:
                next(entries, None)  # the name it had before
            if status == "??" and is_secret(path):
                continue
            top, _, below = path.partition("/")
            if top == "spec" and is_harness_spec_entry(below.partition("/")[0]):
                continue  # the project may have `spec/` files of its own (PBH-67)
            if path in _HARNESS_FILES or _HARNESS_DIRS.match(path):
                continue
            if (self.root / path).resolve() in self._input_files:
                continue
            changed.append(path)
        if changed:
            listed = "".join(f"\n  {path}" for path in changed[:20])
            more = f"\n  ... and {len(changed) - 20} more" if len(changed) > 20 else ""
            raise ProjectNotReady(
                "the project has uncommitted changes, which parallel mode would commit for "
                f"you:{listed}{more}\nCommit them, stash them (`git stash -u`) or add them to "
                ".gitignore, then run again. Or set "
                "implementation.parallel_implementation_enabled: false."
            )

    def _note_secrets(self) -> None:
        def names(*args: str) -> list[str]:
            out = self.git("ls-files", "-z", *args, strip=False)
            return sorted(name for name in out.split("\0") if name and is_secret(name))

        if untracked := names("--others", "--exclude-standard"):
            self._named_secrets.update(untracked)
            self._tell(
                "secret files are not committed, and parallel sessions do not see them: "
                f"{', '.join(untracked)}. Add them to .gitignore; if the tests need one, "
                "list it in implementation.parallel_link_paths."
            )
        if tracked := names("--cached"):
            self._tell(
                f"secret files are already in the git history: {', '.join(tracked)}. The "
                "harness commits no further change to them; consider `git rm --cached`."
            )

    def _tell(self, message: str) -> None:
        self.notices.append(message)
        if self._notify is not None:
            self._notify(message)

    def current_branch(self) -> str:
        return self.git("symbolic-ref", "--short", "-q", "HEAD", check=False).strip()

    def commit_root(self, message: str) -> str:
        """Commit pending changes at the project root (barrier units' output,
        activated acceptance tests, the baseline); no-op if clean. Returns HEAD."""
        return self._commit(self.root, message)

    def _commit(self, cwd: Path, message: str) -> str:
        self.git("add", "-A", cwd=cwd)
        staged = self._staged(cwd)
        if secrets := [name for name in self._staged(cwd, "--diff-filter=d") if is_secret(name)]:
            self.git("reset", "-q", "--", *secrets, cwd=cwd)
            if unnamed := sorted(set(secrets) - self._named_secrets):
                self._named_secrets.update(unnamed)
                self._tell(
                    f"not committed, because they look like secret files: {', '.join(unnamed)}. "
                    "What a session wrote to them is not taken over."
                )
        merging = self._git_ok("rev-parse", "--verify", "-q", "MERGE_HEAD", cwd=cwd)
        has_head = self._git_ok("rev-parse", "--verify", "-q", "HEAD", cwd=cwd)
        if len(staged) > len(secrets) or merging or not has_head:
            self.git("commit", "-q", "--allow-empty", "-m", message, cwd=cwd)
        return self.head(cwd)

    def _staged(self, cwd: Path, *options: str) -> list[str]:
        out = self.git(
            "diff", "--cached", "--name-only", "--no-renames", "-z", *options, cwd=cwd, strip=False
        )
        return [name for name in out.split("\0") if name]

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
            try:
                target.symlink_to(source, target_is_directory=source.is_dir())
            except OSError as exc:
                raise WorkspaceError(
                    f"cannot link {entry!r} into a session's worktree: {exc}. On Windows, "
                    "symbolic links need Developer Mode or an elevated terminal. Switch one of "
                    "them on, or set implementation.parallel_link_paths to [] in "
                    "harness.config.yaml."
                ) from exc

    def commit_session(self, session: Session, message: str) -> str:
        """Commit the session's work on its branch; returns its HEAD."""
        self._drop_committed_secrets(session)
        return self._commit(session.path, message)

    def _drop_committed_secrets(self, session: Session) -> None:
        """If the agent committed a secret itself, undo its commits (keeping
        the files), so that the secret never reaches the integration history."""
        out = self.git(
            "log",
            "--format=",
            "--name-only",
            "--no-renames",
            "--diff-filter=d",
            "-z",
            f"{session.base_commit}..HEAD",
            cwd=session.path,
            strip=False,
        )
        if any(is_secret(name.strip("\n")) for name in out.split("\0")):
            self.git("reset", "-q", "--soft", session.base_commit, cwd=session.path)

    def remove_session(self, session: Session) -> None:
        self._discard(session.path, session.branch)

    def preserve_branch(self, session: Session) -> str:
        """Remove the session's worktree but keep its work under
        `harness/escalated-<slug>[-n]`, which `cleanup_stale` never deletes —
        so a user can still merge an escalated unit by hand. An existing branch
        is never overwritten (PBH-56). Returns the name."""
        if session.path.exists():
            self.git("worktree", "remove", "--force", str(session.path), check=False)
            self.git("worktree", "prune", check=False)
            if session.path.exists():
                _rmtree(session.path)
        base = f"{ESCALATED_BRANCH_PREFIX}{unit_slug(session.unit_id)}"
        commit = self.git("rev-parse", session.branch)
        kept, number = base, 1
        while self._git_ok("rev-parse", "--verify", "-q", f"refs/heads/{kept}"):
            if self.git("rev-parse", f"refs/heads/{kept}") == commit:
                self.git("branch", "-D", session.branch)  # this work is kept already
                return kept
            number += 1
            kept = f"{base}-{number}"
        self.git("branch", "-m", session.branch, kept)
        return kept

    def contains(self, commit: str) -> bool:
        """Whether the project's history has the work of `commit`: merged, or
        brought in another way (e.g. squashed), so that merging it would change
        nothing (PBH-80). `False` if git cannot tell."""
        if self._git_ok("merge-base", "--is-ancestor", commit, "HEAD"):
            return True
        try:
            merged = self.git("merge-tree", "--write-tree", "HEAD", commit)
            return merged == self.git("rev-parse", "HEAD^{tree}")
        except WorkspaceError:  # conflicts, or the commit is gone
            return False

    def branches_of(self, commit: str) -> list[str]:
        """The branches of escalated or unfinished units that hold `commit`.
        None if it is gone."""
        if not self._git_ok("rev-parse", "--verify", "-q", f"{commit}^{{commit}}"):
            return []
        listing = self.git(
            "for-each-ref", "--contains", commit, "--format=%(refname:short)", "refs/heads/"
        )
        prefixes = (ESCALATED_BRANCH_PREFIX, UNIT_BRANCH_PREFIX)
        return [b for b in listing.splitlines() if b.startswith(prefixes)]

    def leftover_session(self, unit_id: str) -> Session | None:
        """The session a parallel run left behind for the unit, if any."""
        slug = unit_slug(unit_id)
        branch = f"{UNIT_BRANCH_PREFIX}{slug}"
        if not self.has_branch(branch):
            return None
        # where the branch started: the oldest entry of its reflog
        started = self.git("reflog", "show", "--format=%H", branch, check=False).split()
        base = started[-1] if started else self.git("merge-base", "HEAD", branch)
        return Session(
            unit_id=unit_id, path=self.worktrees_dir / slug, branch=branch, base_commit=base
        )

    def set_aside_session(self, session: Session) -> str:
        """Keep the session's work on a held-back branch, which no run deletes.
        Returns the name."""
        self._retire_worktree(session)
        name = self.held_back_name(session.unit_id)
        self.git("branch", "-m", session.branch, name)
        return name

    def discard_session(self, session: Session) -> None:
        """Like `remove_session`, for a session this run did not make: files
        git does not keep stay on disk."""
        self._retire_worktree(session)
        self.git("branch", "-D", session.branch)

    def _retire_worktree(self, session: Session) -> None:
        """Remove the session's worktree. If files in it are not committed
        (ignored ones, or secrets such as `.env`), it is moved aside instead, out of
        the reach of later runs."""
        if session.path.exists():
            if self._has_uncommitted_files(session.path):
                aside = self.worktrees_dir.parent / f"{self.worktrees_dir.name}-held-back"
                aside.mkdir(parents=True, exist_ok=True)
                target, number = aside / session.path.name, 1
                while target.exists():
                    number += 1
                    target = aside / f"{session.path.name}-{number}"
                shutil.move(session.path, target)
                self._tell(
                    f"{session.unit_id}: its worktree has files that are not committed; it was "
                    f"moved to {target}"
                )
            else:
                self.git("worktree", "remove", "--force", str(session.path), check=False)
                if session.path.exists():
                    _rmtree(session.path)
        self.git("worktree", "prune", check=False)

    def _has_uncommitted_files(self, worktree: Path) -> bool:
        listing = self.git(
            "ls-files",
            "--others",
            "--directory",
            "-z",
            cwd=worktree,
            strip=False,
        )
        caches = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
        return any(
            not (worktree / name.rstrip("/")).is_symlink() and not caches & set(Path(name).parts)
            for name in listing.split("\0")
            if name
        )

    def restore(self, session: Session, commit: str) -> bool:
        """Bring an escalated unit's kept work into its fresh session. `False`
        if the commit is gone or no longer merges."""
        if not self._git_ok("rev-parse", "--verify", "-q", f"{commit}^{{commit}}"):
            return False
        if self._git_ok("merge", "--no-edit", "-q", commit, cwd=session.path):
            return True
        self._git_ok("merge", "--abort", cwd=session.path)
        return False

    def keep_pending(self, unit_id: str, commit: str) -> None:
        """Hold a finished, unmerged unit's work on a branch `cleanup_stale`
        does not delete."""
        branch = f"{PENDING_BRANCH_PREFIX}{unit_slug(unit_id)}"
        # other work under this name (e.g. of an earlier build) must not be lost
        if self.has_branch(branch) and not self._git_ok(
            "merge-base", "--is-ancestor", branch, commit
        ):
            self._tell(f"earlier held-back work is now on {self.set_aside_pending(unit_id)}")
        self.git("branch", "-f", branch, commit)

    def has_branch(self, branch: str) -> bool:
        """Raises `WorkspaceError` if git cannot tell, so that a failing git is
        never taken for a branch that is gone."""
        listing = self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/")
        return branch in listing.splitlines()

    def held_back_name(self, unit_id: str) -> str:
        """A free branch name for held-back work that is set aside."""
        base = f"{HELD_BACK_BRANCH_PREFIX}{unit_slug(unit_id)}"
        name, number = base, 1
        while self.has_branch(name):
            number += 1
            name = f"{base}-{number}"
        return name

    def hold_back(self, unit_id: str, commit: str) -> str:
        """Keep `commit` on a held-back branch of its own; returns its name."""
        name = self.held_back_name(unit_id)
        self.git("branch", name, commit)
        return name

    def set_aside_pending(self, unit_id: str) -> str:
        """Move the unit's held-back work to a branch of its own that no later
        run touches; returns its name."""
        name = self.held_back_name(unit_id)
        self.git("branch", "-m", f"{PENDING_BRANCH_PREFIX}{unit_slug(unit_id)}", name)
        return name

    def pending_session(self, unit_id: str, base_commit: str) -> Session | None:
        """The session to merge a kept unit from; `None` if its branch is gone."""
        slug = unit_slug(unit_id)
        branch = f"{PENDING_BRANCH_PREFIX}{slug}"
        if not self._git_ok("rev-parse", "--verify", "-q", branch):
            return None
        return Session(
            unit_id=unit_id, path=self.worktrees_dir / slug, branch=branch, base_commit=base_commit
        )

    def drop_pending(self, unit_id: str) -> None:
        self.delete_branch(f"{PENDING_BRANCH_PREFIX}{unit_slug(unit_id)}")

    def kept_branches(self) -> set[str]:
        listing = self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/harness/")
        return {b for b in listing.splitlines() if b.startswith(ESCALATED_BRANCH_PREFIX)}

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
