"""What a sequential run does with the work a parallel run left behind."""

import re

from harness.journal import (
    PendingMerge,
    archive_rounds,
    clear_kept_code,
    clear_pending_merge,
    latest_escalation_for,
    mark_session_rounds,
    read_kept_code,
    read_pending_merge,
    read_rounds,
    rounds_from_session,
    write_kept_code,
)
from harness.stages.context import StageContext
from harness.workspace import (
    PENDING_BRANCH_PREFIX,
    ProjectNotReady,
    Workspace,
    WorkspaceError,
    unit_slug,
)


class Takeover:
    """Takes over, or stops for, unmerged work of a parallel run."""

    def __init__(self, ctx: StageContext) -> None:
        self.ctx = ctx

    def stop_for_held_back_work(self, tickets: list[str]) -> None:
        """A parallel run keeps a finished unit it could not merge (PBH-57).
        Only a parallel run merges it, so a sequential one must not implement
        it again without saying so (PBH-69)."""
        workspace = Workspace(self.ctx.folder.root)
        records = [(t, read_pending_merge(self.ctx.folder, t)) for t in tickets]
        try:
            held = [
                (ticket, branch)
                for ticket, kept in records
                if kept is not None
                and (branch := self._held_back_branch(workspace, ticket, kept)) is not None
            ]
            if not held:
                return
            renames = "; ".join(
                f"`git branch -m {branch} {workspace.held_back_name(ticket)}`"
                for ticket, branch in held
            )
        except (WorkspaceError, OSError) as exc:
            raise ProjectNotReady(
                "finished work may be held back for merging, but git cannot tell; nothing "
                f"was implemented or deleted. Repair the repository and run again: {exc}"
            ) from exc
        names = ", ".join(f"{ticket} (branch {branch})" for ticket, branch in held)
        raise ProjectNotReady(
            f"finished work is held back for merging: {names}. Only a parallel run merges it; "
            "nothing was implemented or deleted. Either switch parallel mode on again "
            "(implementation.parallel_implementation_enabled: true and max_parallel_sessions: 2 "
            "or more) and run again, or, to implement it anew instead, rename the branch: "
            f"{renames}"
        )

    def take_over_from_parallel_run(self, tickets: list[str]) -> None:
        """A parallel run keeps the code of an escalated or interrupted unit on
        a branch or in a worktree, but its records in the project's journal. A
        sequential run must not take those for work in the project (PBH-80)."""
        self.ctx.code_elsewhere = set()
        workspace = Workspace(self.ctx.folder.root, notify=self.ctx.notify)
        try:
            self._check_escalated_code(workspace, tickets)
            # git is only asked where a parallel run has been: a project that
            # never had one must not depend on it
            ran_parallel = self.ctx.folder.journal_sessions_json.is_file()
            for ticket in tickets:
                if ran_parallel or workspace.worktrees_dir.is_dir():
                    self._set_aside_interrupted(workspace, ticket)
                self._drop_rounds_of_lost_sessions(ticket)
        except ProjectNotReady:
            raise  # also a `WorkspaceError`, but it says itself what to do
        except (WorkspaceError, OSError) as exc:
            raise ProjectNotReady(
                "a parallel run left work behind, but git cannot tell about it; nothing was "
                f"deleted. Repair the repository (worktrees are in {workspace.worktrees_dir}) "
                f"and run again: {exc}"
            ) from exc

    def _check_escalated_code(self, workspace: Workspace, tickets: list[str]) -> None:
        stops: list[str] = []
        for ticket in tickets:
            kept = read_kept_code(self.ctx.folder, ticket)
            escalation = latest_escalation_for(self.ctx.folder, ticket)
            if kept is None or escalation is None or escalation.resolution is None:
                continue  # an open escalation stops the run at the unit itself
            commit, basis = kept
            if basis != self.ctx.decision_key(ticket) or workspace.contains(commit):
                continue
            # either attempt of a failed merge may be the one merged by hand
            if any(
                workspace.contains(branch.rstrip("."))
                for branch in re.findall(r"harness/escalated-[\w.-]+", escalation.context)
            ):
                continue
            branches = workspace.branches_of(commit)
            if not branches:
                self.ctx.code_elsewhere.add(ticket)
                self.ctx.notify(
                    f"the code of {ticket} from a parallel run is not in the project and its "
                    "branch was removed or renamed; the ticket is implemented again"
                )
                continue
            branch = branches[0]
            stops.append(
                f"{ticket} (branch {branch}): merge it with `git merge {branch}` and commit, "
                "or, to implement it anew instead, rename the branch with "
                f"`git branch -m {branch} {workspace.held_back_name(ticket)}`"
            )
        if stops:
            raise ProjectNotReady(
                "the code of an escalated unit is only on a branch of the parallel run, not in "
                f"the project; nothing was implemented or deleted. {'; '.join(stops)}. You can "
                "also switch parallel mode on again "
                "(implementation.parallel_implementation_enabled: true and "
                "max_parallel_sessions: 2 or more) and run again."
            )

    def _set_aside_interrupted(self, workspace: Workspace, ticket: str) -> None:
        """A parallel run would start an interrupted unit over; so does this
        one, but its work is kept."""
        session = workspace.leftover_session(ticket)
        escalation = latest_escalation_for(self.ctx.folder, ticket)
        if session is None or (escalation is not None and escalation.resolution is None):
            return
        head = (
            workspace.commit_session(session, f"{ticket}: interrupted")
            if session.path.exists()
            else workspace.git("rev-parse", session.branch)
        )
        contained = workspace.contains(head)
        # not by the base alone: an expired reflog gives a later one
        worked = head != session.base_commit or not contained
        if worked and contained:
            workspace.discard_session(session)  # merged: its rounds hold
            mark_session_rounds(self.ctx.folder, ticket, False)
            return
        # first: a kill from here on must not leave rounds without their marker
        archive_rounds(self.ctx.folder, ticket)
        if not worked:
            workspace.discard_session(session)
            return
        write_kept_code(self.ctx.folder, ticket, head, self.ctx.decision_key(ticket))
        name = workspace.set_aside_session(session)
        self.ctx.code_elsewhere.add(ticket)
        self.ctx.notify(
            f"{ticket} was interrupted in a parallel run and is implemented again; its "
            f"unmerged work is kept on {name}"
        )

    def _drop_rounds_of_lost_sessions(self, ticket: str) -> None:
        """Rounds made in a parallel session whose branch is gone or renamed,
        e.g. after a kill: the next round must start from the project."""
        escalation = latest_escalation_for(self.ctx.folder, ticket)
        if (
            not rounds_from_session(self.ctx.folder, ticket)
            or not read_rounds(self.ctx.folder, ticket)
            or (escalation is not None and escalation.resolution is None)
        ):
            return
        archive_rounds(self.ctx.folder, ticket)
        mark_session_rounds(self.ctx.folder, ticket, False)
        self.ctx.notify(
            f"{ticket} was reviewed in a parallel run but not merged; it is implemented again "
            "(the harness/* branches keep the earlier work)"
        )

    def _held_back_branch(
        self, workspace: Workspace, ticket: str, kept: PendingMerge
    ) -> str | None:
        """The branch a run has to stop for, or `None` if `ticket` is to be
        implemented again."""
        branch = f"{PENDING_BRANCH_PREFIX}{unit_slug(ticket)}"
        if not workspace.has_branch(branch):
            self.ctx.notify(
                f"the branch {branch} with held-back work of {ticket} was removed or renamed; "
                "the ticket is implemented again"
            )
        elif kept.basis == self.ctx.decision_key(ticket) and workspace.contains(kept.commit):
            workspace.drop_pending(ticket)
            clear_pending_merge(self.ctx.folder, ticket)
            clear_kept_code(self.ctx.folder, ticket)
            mark_session_rounds(self.ctx.folder, ticket, False)
            self.ctx.notify(
                f"the held-back work of {ticket} is in the project: it was merged by hand"
            )
            return None
        elif kept.basis != self.ctx.decision_key(ticket):
            name = workspace.set_aside_pending(ticket)
            self.ctx.notify(
                f"the finished work of {ticket} was made before the ticket changed; it is "
                f"implemented again and the earlier work is kept on {name}"
            )
        else:
            return branch
        # the journalled review rounds are about code that is not in the
        # project: judged by them, the ticket would count as done without it
        archive_rounds(self.ctx.folder, ticket)
        clear_pending_merge(self.ctx.folder, ticket)
        return None
