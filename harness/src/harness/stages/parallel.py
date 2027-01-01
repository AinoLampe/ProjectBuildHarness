"""Parallel scheduling and integration for Stage 3 (PBH-8, PBH-9).

Used only when `implementation.parallel_implementation_enabled` is on and
more than one session is allowed. Per epic, in order:

1. the acceptance-test unit runs as a barrier on the project root;
2. tickets are dispatched from the dependency graph's ready set to a bounded
   worker pool — each in its own git worktree — as soon as all their
   dependencies are *merged* into the integration branch;
3. every finished unit is integrated (merged) one at a time, in the main
   thread, in the order the units finish (units that finish together: by
   ticket id); conflicts go through a resolver agent, then
   re-implementation, then escalation;
4. the epic close gate runs as a barrier on the integrated tree.

An escalated or failed unit blocks only its own transitive dependents.
"""

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime

from harness.adapters.claude_cli import UsageLimitReached
from harness.adapters.coding import CodingAgentAdapter
from harness.budget import BudgetGuard
from harness.build_plan import EpicSpec, TicketSpec, acceptance_unit_id, close_unit_id
from harness.contracts import Proposal
from harness.core.errors import BudgetExceeded, EscalationRequired
from harness.core.names import SUPERSEDED, merge_unit_id
from harness.core.session import current_session
from harness.dag import TicketNode, edges_within, ready_nodes, transitive_dependents
from harness.journal import (
    DecisionRecord,
    EscalationRecord,
    MergeRecord,
    MergeStatus,
    PendingMerge,
    SessionRecord,
    archive_rounds,
    clear_kept_code,
    clear_pending_merge,
    clear_sessions,
    latest_escalation_for,
    open_escalations,
    read_kept_code,
    read_pending_merge,
    read_progress,
    record_decision,
    record_escalation,
    record_merge,
    resolve_escalation,
    update_session,
    write_kept_code,
    write_pending_merge,
)
from harness.prompts import render_prompt
from harness.stages.context import StageContext
from harness.stages.dialogue import ReviewDialogue
from harness.stages.epics import EpicUnits
from harness.stages.escalations import Escalations
from harness.stages.review import run_objective_checks
from harness.stages.units import DialogueOutcome, DialogueUnit
from harness.workspace import Session, Workspace, WorkspaceError


@dataclass(frozen=True)
class _Attempt:
    """The result of one try to merge a unit into the integration branch."""

    status: MergeStatus | None  # None = not integrated
    conflicts: list[str]
    detail: str = ""


class _ReimplementationEscalated(Exception):
    """The second implementation of a unit did not get through either."""

    def __init__(self, branch: str | None) -> None:
        super().__init__(branch)
        self.branch = branch  # where its work is kept, if it changed anything


def keep_escalated(stage: StageContext, ws: Workspace, session: Session) -> str | None:
    """Keep an escalated unit's code on its `harness/escalated-*` branch and
    return that branch. A session without new work leaves what was kept before
    alone."""
    if not session.path.exists():
        return None
    head = ws.commit_session(session, f"{session.unit_id}: escalated")
    if head == session.base_commit:
        return None
    # recorded before the branch is renamed: a kill in between loses nothing
    write_kept_code(
        stage.folder,
        session.unit_id,
        head,
        stage.decision_key(session.unit_id),
    )
    return ws.preserve_branch(session)


class Integrator:
    """The merge queue: serial integration of finished units."""

    def __init__(
        self,
        stage: StageContext,
        adapter: CodingAgentAdapter,
        workspace: Workspace,
        specs: dict[str, TicketSpec],
    ) -> None:
        self.stage = stage
        self.adapter = adapter
        self.ws = workspace
        self.specs = specs
        self.merged: list[str] = []  # tickets integrated so far, in order
        # the newest finished work of the unit being integrated
        self.latest: tuple[str, Session, DialogueOutcome] | None = None

    # -- public ----------------------------------------------------------------

    def integrate(self, session: Session, outcome: DialogueOutcome) -> DialogueOutcome | None:
        """Merge `session`'s branch into the integration branch. Returns the
        outcome to record as progress (possibly from a re-implementation), or
        `None` if the unit is escalated and must block its dependents."""
        ticket = session.unit_id
        spec = self.specs[ticket]
        self.latest = None  # never another unit's work, also if the next line fails
        self.latest = (
            (self.ws.head(session.path), session, outcome)
            if session.path.exists()
            else (self.ws.git("rev-parse", session.branch), session, outcome)
        )
        pending = latest_escalation_for(self.stage.folder, merge_unit_id(ticket))
        if pending is not None and pending.resolution is None:
            return None  # an unanswered merge escalation from an earlier run

        first = self._attempt(session, spec, resolver_allowed=True)
        if first.status is not None:
            self._note(ticket, first)
            self.ws.remove_session(session)
            return outcome

        # step 2: re-implement on top of the updated integration branch
        reason = first.detail or "merge conflict"
        earlier = self.ws.kept_branches()
        kept = self.ws.preserve_branch(session)  # the first attempt stays recoverable
        try:
            fresh_session, fresh_outcome = self._reimplement(spec, reason)
            self.latest = (self.ws.head(fresh_session.path), fresh_session, fresh_outcome)
        except _ReimplementationEscalated as failure:
            branches = f"The first attempt, which could not be merged, is kept on {kept}"
            if failure.branch is not None:
                branches += f", the re-implementation on {failure.branch}"
            if read_kept_code(self.stage.folder, ticket) is None:
                self._record_attempt(ticket, failure.branch or kept)
            self._escalate(ticket, first, "the re-implementation escalated too", branches)
            return None
        second = self._attempt(fresh_session, spec, resolver_allowed=False)
        if second.status is not None:
            self.ws.remove_session(fresh_session)
            if kept not in earlier:  # an earlier run's branch stays
                self.ws.delete_branch(kept)
            self._note(ticket, _Attempt("reimplemented", first.conflicts, reason))
            return fresh_outcome

        # step 3: the user decides; both attempts stay as branches
        second_kept = self.ws.preserve_branch(fresh_session)
        self._record_attempt(ticket, second_kept)
        self._escalate(
            ticket,
            second,
            second.detail or reason,
            f"The work is kept on branch(es): {kept}, {second_kept}",
        )
        return None

    def _record_attempt(self, ticket: str, branch: str) -> None:
        """Say where the newest code of an escalated merge is (PBH-80)."""
        write_kept_code(
            self.stage.folder,
            ticket,
            self.ws.git("rev-parse", branch),
            self.stage.decision_key(ticket),
        )

    # -- one merge attempt -------------------------------------------------------

    def _attempt(self, session: Session, spec: TicketSpec, *, resolver_allowed: bool) -> _Attempt:
        ticket = spec.id
        merge_session = self.ws.create_session(f"merge-{ticket}")
        try:
            conflicts = self.ws.start_merge(merge_session, session.branch)
            view = self.stage.session_view(merge_session.path)
            status: MergeStatus = "clean"
            if conflicts:
                if not resolver_allowed:
                    return _Attempt(None, conflicts, f"conflict in {', '.join(conflicts)}")
                if not self._resolve(view, merge_session, spec, conflicts):
                    return _Attempt(None, conflicts, f"conflict in {', '.join(conflicts)}")
                status = "resolved"
            self.ws.commit_merge(merge_session, f"{ticket}: merge into integration branch")
            if self.stage.require_tests_green:
                checks = run_objective_checks(view.sandbox, [], self.stage.checks)
                if not checks.all_passed:
                    return _Attempt(
                        None,
                        conflicts,
                        f"regression on the integrated tree after merging {ticket}:\n"
                        f"{checks.output[-1500:]}",
                    )
            self.ws.fast_forward_integration(merge_session)
            self.merged.append(ticket)
            return _Attempt(status, conflicts)
        finally:
            self.ws.remove_session(merge_session)

    def _resolve(
        self, view: StageContext, merge_session: Session, spec: TicketSpec, conflicts: list[str]
    ) -> bool:
        """Step 1: a resolver agent resolves the conflict markers, then the
        normal checks + reviewer rounds judge the resolution."""
        stage = self.stage
        unit_id = merge_unit_id(spec.id)
        escalation = latest_escalation_for(stage.folder, unit_id)
        decision = Escalations(stage).decision_for(unit_id, escalation)
        human = decision.resolution if decision is not None else None
        integration_summary = (
            "\n".join(
                f"- {t}: {self._summary(t)}\n{self.specs[t].text.strip()[:1200]}"
                for t in self.merged
                if t in self.specs
            )
            or "(no other ticket has been merged since this one started)"
        )
        prompt = render_prompt(
            "merge_resolve",
            stage.prompt_version,
            {
                "ticket_id": spec.id,
                "ticket_text": spec.text,
                "conflicted_files": "\n".join(f"- {c}" for c in conflicts),
                "integration_summary": integration_summary,
                "frozen_concept_path": stage.concept_path,
                "frozen_guidelines_path": stage.guidelines_path,
            },
            template_dir=stage.template_dir,
        )
        unit = DialogueUnit(
            unit_id=unit_id,
            ticket_text=spec.text,
            first_prompt=stage.with_human_resolution(prompt, human),
            round_prompt=lambda ctx: view.render_round(unit_id, spec.text, ctx, spec.epic),
            review=view.gate_review(unit_id, spec.text, []),
            escalation_kind="merge_conflict",
        )
        token = current_session.set(unit_id)
        try:
            ReviewDialogue(view).run(self.adapter, unit)
        except EscalationRequired:
            # the resolver did not get there; the next step supersedes this
            resolve_escalation(
                stage.folder,
                unit_id,
                f"{SUPERSEDED}: the unit is re-implemented on the updated integration branch",
                stage.clock.now(),
            )
            return False
        finally:
            current_session.reset(token)
            archive_rounds(stage.folder, unit_id)  # never reused by a later attempt
        return not self.ws.leftover_markers(merge_session, conflicts)

    def _reimplement(self, spec: TicketSpec, reason: str) -> tuple[Session, DialogueOutcome]:
        """Step 2: forget the unit's first attempt and implement it again on
        the current integration branch, with a note about what went wrong."""
        stage = self.stage
        archive_rounds(stage.folder, spec.id)
        clear_kept_code(stage.folder, spec.id)  # no longer the latest attempt
        record_decision(
            stage.folder,
            DecisionRecord(
                timestamp=stage.clock.now(),
                ticket=spec.id,
                conflict=reason,
                resolution="the unit is implemented again on the updated integration branch",
                reasoning="the resolver agent could not integrate the first attempt (PBH-9)",
            ),
        )
        session = self.ws.create_session(spec.id)
        view = stage.session_view(session.path)
        escalation = latest_escalation_for(stage.folder, spec.id)
        resolution = escalation.resolution if escalation is not None else None
        unit = view.ticket_unit(spec, resolution)
        note = (
            "\n\n## Integration note\nA first implementation of this ticket could not be merged "
            "into the integration branch other tickets have been merged into in the meantime "
            f"({reason}). Implement it again on the current state of the code and build on, "
            "do not overwrite, what is already there."
        )
        unit = replace(unit, first_prompt=unit.first_prompt + note)
        token = current_session.set(spec.id)
        try:
            outcome = ReviewDialogue(view).run(self.adapter, unit)
        except EscalationRequired as exc:
            raise _ReimplementationEscalated(keep_escalated(stage, self.ws, session)) from exc
        finally:
            current_session.reset(token)
        self.ws.commit_session(session, f"{spec.id}: {outcome.summary[:70]}")
        return session, outcome

    # -- bookkeeping ---------------------------------------------------------------

    def _summary(self, ticket: str) -> str:
        for entry in read_progress(self.stage.folder):
            if entry.ticket == ticket:
                return entry.summary
        return "(merged in this run)"

    def _note(self, ticket: str, attempt: _Attempt) -> None:
        status = attempt.status
        assert status is not None
        stage = self.stage
        record_merge(
            stage.folder,
            MergeRecord(
                timestamp=stage.clock.now(),
                unit=ticket,
                status=status,
                conflicts=attempt.conflicts,
                detail=attempt.detail,
            ),
        )
        if status != "clean":
            record_decision(
                stage.folder,
                DecisionRecord(
                    timestamp=stage.clock.now(),
                    ticket=ticket,
                    conflict=f"merge conflict in {', '.join(attempt.conflicts) or 'the tree'}",
                    resolution=(
                        "resolved by the resolver agent and approved in review"
                        if status == "resolved"
                        else "the unit was re-implemented on the updated integration branch"
                    ),
                    reasoning="parallel implementation merge handling (PBH-9)",
                ),
            )

    def _escalate(self, ticket: str, attempt: _Attempt, detail: str, branches: str) -> None:
        stage = self.stage
        record_merge(
            stage.folder,
            MergeRecord(
                timestamp=stage.clock.now(),
                unit=ticket,
                status="escalated",
                conflicts=attempt.conflicts,
                detail=detail,
            ),
        )
        standing = latest_escalation_for(stage.folder, ticket)
        if standing is not None and standing.resolution is None:
            # the re-implementation's own review escalation stays the one to
            # answer; it has to say where the work is (PBH-68)
            record_escalation(
                stage.folder,
                standing.model_copy(
                    update={
                        "timestamp": stage.clock.now(),
                        "context": f"{standing.context} [{branches}.]",
                    }
                ),
            )
            return
        record_escalation(
            stage.folder,
            EscalationRecord(
                timestamp=stage.clock.now(),
                basis=stage.decision_key(ticket),
                kind="merge_conflict",
                ticket=ticket,
                context=(
                    f"{ticket} could not be merged into the integration branch: {detail}. "
                    f"The resolver agent and a re-implementation both failed. {branches}."
                ),
                proposals=[
                    Proposal(
                        id=1,
                        title="Retry with a different approach",
                        description=(
                            "Implement the ticket again with an explicit instruction to avoid "
                            "the files that conflict."
                        ),
                        action="change_approach",
                        recommended=True,
                    ),
                    Proposal(
                        id=2,
                        title="Split the ticket",
                        description=(
                            "Retry with the instruction to keep the overlapping part separate. "
                            "The harness does not split the ticket itself."
                        ),
                        action="split_ticket",
                    ),
                    Proposal(
                        id=3,
                        title="Resolve the conflict by hand",
                        description=(
                            "Merge the kept harness/escalated-* branch yourself, then record the "
                            "answer here."
                        ),
                        action="other",
                    ),
                ],
            ),
        )


# -- the scheduler ------------------------------------------------------------------


def _worse(fatal: BaseException | None, error: BaseException) -> BaseException:
    """The error the run ends with: a usage limit pauses it, so it wins."""
    if fatal is None or isinstance(error, UsageLimitReached):
        return error
    return fatal


def _as_is(outcome: DialogueOutcome) -> DialogueOutcome:
    """The "session" of a unit that only still has to be merged."""
    return outcome


def run_epics_parallel(
    stage: StageContext,
    adapter: CodingAgentAdapter,
    specs: dict[str, TicketSpec],
    epics_by_id: dict[str, EpicSpec],
    grouped_order: list[tuple[str, list[str]]],
    completed: set[str],
) -> list[str]:
    """Run all epics in parallel mode. Returns the blocking questions
    (open escalations, skipped epics); raises `BudgetExceeded` if the budget
    stopped the run before everything was done."""
    ws = Workspace(
        stage.folder.root,
        link_paths=stage.parallel_link_paths,
        notify=stage.notify,
        input_files=stage.input_files,
    )
    _discard_unmerged(stage, ws, specs, completed)
    run = _EpicRun(stage, adapter, ws, specs, completed)
    for epic_id, ticket_ids in grouped_order:
        run.epic(epics_by_id[epic_id], ticket_ids)
    questions = [
        f"[{e.kind}] {e.ticket or 'run'}: {e.context}" for e in open_escalations(stage.folder)
    ]
    return [*questions, *run.notes] if run.blocked else []


def _discard_unmerged(
    stage: StageContext, ws: Workspace, specs: dict[str, TicketSpec], completed: set[str]
) -> None:
    """Make the repository ready: a unit that was started but not merged
    restarts."""
    ws.ensure_repo()
    ws.cleanup_stale()
    for ticket in specs:
        # their worktrees are gone, so journalled rounds would describe code
        # that no longer exists: start those units over from round 1
        if ticket not in completed:
            Escalations(stage).stop_before_dropping_findings(ticket)
            archive_rounds(stage.folder, ticket)
        # a resolver's findings are about a merge that is discarded here: say so
        Escalations(stage).tell_of_dropped_findings(merge_unit_id(ticket))
        archive_rounds(stage.folder, merge_unit_id(ticket))
    clear_sessions(stage.folder)


class _EpicRun:
    """The epics of one parallel run, each after the ones it depends on."""

    def __init__(
        self,
        stage: StageContext,
        adapter: CodingAgentAdapter,
        ws: Workspace,
        specs: dict[str, TicketSpec],
        completed: set[str],
    ) -> None:
        self.stage = stage
        self.adapter = adapter
        self.ws = ws
        self.specs = specs
        self.completed = completed
        self.integrator = Integrator(stage, adapter, ws, specs)
        self.blocked: set[str] = set()
        self.notes: list[str] = []

    def epic(self, epic: EpicSpec, ticket_ids: list[str]) -> None:
        waiting_on = sorted(set(epic.depends_on_epics) & self.blocked)
        if waiting_on:
            self.blocked.add(epic.id)
            self.notes.append(f"{epic.id} was not started: blocked by {', '.join(waiting_on)}")
        elif not self._run_epic(epic, ticket_ids):
            self.blocked.add(epic.id)

    def _run_epic(self, epic: EpicSpec, ticket_ids: list[str]) -> bool:
        """Whether the epic is closed."""
        units = EpicUnits(self.stage)
        if self.stage.epics_acceptance_tests and not self._barrier(
            acceptance_unit_id(epic.id), lambda: units.run_acceptance(self.adapter, epic)
        ):
            return False
        failed = self._run_tickets(ticket_ids)
        if failed:
            self.notes.append(
                f"{epic.id} cannot close: {', '.join(sorted(failed))} blocked "
                "(escalated or dependent on an escalated unit)"
            )
            return False
        return self._barrier(close_unit_id(epic.id), lambda: units.run_gate(self.adapter, epic))

    def _barrier(self, unit_id: str, run: Callable[[], DialogueOutcome]) -> bool:
        """A unit that runs alone, on the project root."""
        if unit_id in self.completed:
            return True
        try:
            self.stage.record_unit(unit_id, run())
        except EscalationRequired:
            return False
        self.ws.commit_root(f"{unit_id}: barrier unit finished")
        return True

    def _run_tickets(self, ticket_ids: list[str]) -> set[str]:
        scheduler = _TicketScheduler(
            self.stage, self.adapter, self.ws, self.integrator, self.specs, self.completed
        )
        # only while sessions run: the barrier units write to `spec/` themselves
        self.stage.guard_project()
        try:
            return scheduler.run(ticket_ids)
        finally:
            self.stage.release_project()


class _TicketScheduler:
    """Bounded worker pool over the ready set of one epic's tickets."""

    def __init__(
        self,
        stage: StageContext,
        adapter: CodingAgentAdapter,
        ws: Workspace,
        integrator: Integrator,
        specs: dict[str, TicketSpec],
        completed: set[str],
    ) -> None:
        self.stage = stage
        self.adapter = adapter
        self.ws = ws
        self.integrator = integrator
        self.specs = specs
        self.completed = completed

    def _worker(self, session: Session, spec: TicketSpec) -> DialogueOutcome:
        token = current_session.set(spec.id)
        try:
            view = self.stage.session_view(session.path)
            self._restore_code(view, session)
            outcome = ReviewDialogue(view).implement_ticket(self.adapter, spec)
            self.ws.commit_session(session, f"{spec.id}: {outcome.summary[:70]}")
            return outcome
        finally:
            current_session.reset(token)

    def run(self, ticket_ids: list[str]) -> set[str]:
        """Implement and integrate the epic's tickets; returns the ids that
        could not be completed because a unit escalated."""
        self._plan(ticket_ids)
        try:
            with ThreadPoolExecutor(max_workers=self.stage.max_parallel_sessions) as pool:
                while True:
                    self._start_ready(pool)
                    if not self.running:
                        break
                    finished: set[Future[DialogueOutcome]]
                    finished, _pending = wait(list(self.running), return_when=FIRST_COMPLETED)
                    for future in sorted(finished, key=lambda f: self.running[f][0]):
                        self._finish(future)
        finally:
            for ticket, session in self.running.values():
                self._mark(ticket, session, "failed", self.started[ticket])
        return self._result(ticket_ids)

    def _plan(self, ticket_ids: list[str]) -> None:
        self.nodes = edges_within(
            [
                TicketNode(id=t, depends_on=self.specs[t].depends_on, blocks=self.specs[t].blocks)
                for t in ticket_ids
            ],
            set(ticket_ids),
        )
        self.done = {t for t in ticket_ids if t in self.completed}
        self.failed: set[str] = set()
        self.blocked: set[str] = set()
        self.running: dict[Future[DialogueOutcome], tuple[str, Session]] = {}
        self.started: dict[str, datetime] = {}
        self.budget_halted = False
        self.fatal: BaseException | None = None
        for ticket in set(ticket_ids) - self.done:
            # it could not be merged before the user answers: implementing it
            # now would be paid for and thrown away, held-back work with it
            waiting = latest_escalation_for(self.stage.folder, merge_unit_id(ticket))
            if waiting is not None and waiting.resolution is None:
                self._fail(ticket)

    def _fail(self, ticket: str) -> None:
        self.failed.add(ticket)
        self.blocked.update(transitive_dependents(self.nodes, ticket))

    def _start_ready(self, pool: ThreadPoolExecutor) -> None:
        """Start the tickets whose dependencies are merged, while there is room."""
        if self.budget_halted or self.fatal is not None:
            return
        ready = ready_nodes(
            self.nodes,
            self.done,
            excluded={t for t, _ in self.running.values()} | self.failed | self.blocked,
        )
        for ticket in ready:
            if len(self.running) >= self.stage.max_parallel_sessions:
                return
            if not self._start(pool, ticket):
                return

    def _start(self, pool: ThreadPoolExecutor, ticket: str) -> bool:
        """Start one ticket; `False` if no further one can be started now."""
        stage = self.stage
        kept = self._kept_work(ticket)
        if kept is not None:
            session = kept[0]
        else:
            if not self._reserve(ticket):
                return False
            try:
                session = self.ws.create_session(ticket)
            except WorkspaceError as exc:
                self.fatal = exc
                return False
        self.started[ticket] = stage.clock.now()
        self._mark(ticket, session, "running", self.started[ticket])
        future = (
            pool.submit(self._worker, session, self.specs[ticket])
            if kept is None
            else pool.submit(_as_is, kept[1])
        )
        self.running[future] = (ticket, session)
        return True

    def _reserve(self, ticket: str) -> bool:
        """Set the session's budget aside, if the run has a budget."""
        budget: BudgetGuard | None = self.stage.budget
        if budget is None:
            return True
        try:
            budget.reserve(ticket, self.stage.session_reserve_usd)
        except BudgetExceeded:
            if not self.running:
                self.budget_halted = True  # really exhausted: stop for good
            return False  # else wait for a running session to free its reservation
        return True

    def _finish(self, future: "Future[DialogueOutcome]") -> None:
        """Take the result of a session that has ended."""
        ticket, session = self.running.pop(future)
        if self.stage.budget is not None:
            self.stage.budget.release(ticket)
        error = future.exception()
        if error is None:
            self._integrate(ticket, session, future.result())
        else:
            self._session_failed(ticket, session, error)

    def _integrate(self, ticket: str, session: Session, result: DialogueOutcome) -> None:
        began = self.started[ticket]
        try:
            outcome = self.integrator.integrate(session, result)
        except WorkspaceError as exc:
            self._escalate_git_failure(ticket, exc, self._hold_back(ticket))
            self._mark(ticket, session, "failed", began)
            self._fail(ticket)
            return
        except BudgetExceeded:
            # this unit needed another call to be integrated; the other
            # finished ones are still merged (PBH-51)
            self.budget_halted = True
            self._keep_for_next_run(ticket)
            self._mark(ticket, session, "failed", began)
            return
        except Exception as exc:
            # no new tickets; running sessions finish and are merged if
            # possible, else kept (PBH-57)
            self._keep_for_next_run(ticket)
            self._mark(ticket, session, "failed", began)
            self.fatal = self.fatal or exc
            return
        self._forget_kept_work(ticket)
        if outcome is None:
            self._mark(ticket, session, "failed", began)
            self._fail(ticket)
        else:
            self.stage.record_unit(ticket, outcome)
            self._mark(ticket, session, "merged", began)
            self.done.add(ticket)

    def _session_failed(self, ticket: str, session: Session, error: BaseException) -> None:
        began = self.started[ticket]
        if isinstance(error, EscalationRequired):
            keep_escalated(self.stage, self.ws, session)
            self._mark(ticket, session, "failed", began)
            self._fail(ticket)
            return
        self._mark(ticket, session, "failed", began)
        if isinstance(error, BudgetExceeded):
            self.budget_halted = True
        else:
            self.fatal = _worse(self.fatal, error)

    def _result(self, ticket_ids: list[str]) -> set[str]:
        if self.fatal is not None:
            raise self.fatal
        remaining = set(ticket_ids) - self.done - self.failed - self.blocked
        if self.budget_halted and remaining:
            raise BudgetExceeded(
                f"the budget is exhausted: {len(remaining)} unit(s) not started or unfinished "
                f"({', '.join(sorted(remaining))})"
            )
        return self.failed | self.blocked

    def _kept_work(self, ticket: str) -> tuple[Session, DialogueOutcome] | None:
        """A finished unit an earlier run could not merge (PBH-57)."""
        stage = self.stage
        kept = read_pending_merge(stage.folder, ticket)
        if kept is None:
            return None
        session = self.ws.pending_session(ticket, kept.base_commit)
        if session is None:
            clear_pending_merge(stage.folder, ticket)
            return None
        if kept.basis != stage.decision_key(ticket):
            name = self.ws.set_aside_pending(ticket)
            clear_pending_merge(stage.folder, ticket)
            stage.notify(
                f"the finished work of {ticket} was made before the ticket changed; it is "
                f"implemented again and the earlier work is kept on {name}"
            )
            return None
        return session, DialogueOutcome(kept.report, kept.summary, kept.rounds)

    def _hold_back(self, ticket: str) -> str | None:
        """After a git error: put the finished work on a branch no run deletes
        (PBH-69). If git cannot even do that, what is held back stays as it is."""
        latest = self.integrator.latest
        if latest is None:
            return None
        try:
            name = self.ws.hold_back(ticket, latest[0])
            clear_kept_code(self.stage.folder, ticket)  # this work is newer
            self._forget_kept_work(ticket)
        except WorkspaceError:
            return None
        return name

    def _keep_for_next_run(self, ticket: str) -> None:
        assert self.integrator.latest is not None
        commit, session, outcome = self.integrator.latest
        self.ws.keep_pending(ticket, commit)
        clear_kept_code(self.stage.folder, ticket)  # this work is newer
        write_pending_merge(
            self.stage.folder,
            ticket,
            PendingMerge(
                commit=commit,
                base_commit=session.base_commit,
                basis=self.stage.decision_key(ticket),
                summary=outcome.summary,
                rounds=outcome.rounds,
                report=outcome.report,
            ),
        )

    def _forget_kept_work(self, ticket: str) -> None:
        """After the unit was integrated: drop what was held back for it."""
        # a branch without a record is from an earlier build: it stays
        if read_pending_merge(self.stage.folder, ticket) is not None:
            self.ws.drop_pending(ticket)
        clear_pending_merge(self.stage.folder, ticket)

    def _restore_code(self, view: StageContext, session: Session) -> None:
        """To finish a unit on the user's decision, its session needs the code
        the decision is about."""
        stage, unit = self.stage, session.unit_id
        escalation = latest_escalation_for(stage.folder, unit)
        kept = read_kept_code(stage.folder, unit)
        if escalation is None or kept is None:
            return
        view.code_restored = True
        settles = Escalations(view).settles(escalation)
        current = kept[1] == stage.decision_key(unit)
        wanted = settles and current
        view.code_restored = wanted and self.ws.restore(session, kept[0])
        view.restore_failed = wanted and not view.code_restored
        if view.restore_failed:
            branches = ", ".join(self.ws.branches_of(kept[0])) or "(branch removed)"
            stage.notify(
                f"the accepted code of {unit} no longer merges; the ticket is implemented "
                f"again and your decision closes nothing. The code is on {branches}"
            )

    def _escalate_git_failure(self, ticket: str, error: WorkspaceError, branch: str | None) -> None:
        record_escalation(
            self.stage.folder,
            EscalationRecord(
                timestamp=self.stage.clock.now(),
                basis=self.stage.decision_key(ticket),
                kind="merge_conflict",
                ticket=ticket,
                context=f"integrating {ticket} failed with a git error: {error}"
                + (f". The finished work is kept on {branch}." if branch else ""),
                proposals=[
                    Proposal(
                        id=1,
                        title="Retry after fixing the git problem",
                        description=(
                            "Fix what the git error names, then implement and integrate the "
                            "ticket again."
                        ),
                        action="other",
                        recommended=True,
                    ),
                    Proposal(
                        id=2,
                        title="Retry with a different approach",
                        description=(
                            "Implement the ticket again with an explicit instruction to change "
                            "approach."
                        ),
                        action="change_approach",
                    ),
                ],
            ),
        )

    def _mark(self, ticket: str, session: Session, state: str, started: datetime) -> None:
        stage = self.stage
        update_session(
            stage.folder,
            SessionRecord(
                unit=ticket,
                worktree=str(session.path),
                state=state,  # type: ignore[arg-type]
                started=started,
            ),
        )
