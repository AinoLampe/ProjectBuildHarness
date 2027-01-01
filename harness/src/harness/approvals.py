"""Approvals: which stage result still needs the user's decision, applying
it, and what a rejection or a proposed concept change starts. `harness gate`
records its decisions with the same functions."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from harness.artifacts import stage_artifacts
from harness.completion import approval_state, edited_since, stage_steps, unfinished_stages
from harness.concept_change import (
    ConceptChange,
    approval_text,
    concept_hash,
    drop_change,
    keep_concept_instruction,
    read_change,
    without_header,
    write_change,
)
from harness.config import HarnessConfig
from harness.core.clock import Clock, archive_stamp
from harness.core.errors import GateRejected, StageError
from harness.core.hashing import sha256_text
from harness.folder import ProjectFolder
from harness.gates import ApprovalRequest, GateIO, GatePolicy, apply_gate
from harness.increments import SpecArchive
from harness.journal import (
    GateOutcome,
    active_increment,
    edited_before_rerun,
    latest_gate_outcome,
    record_gate_outcome,
    stage_files,
)
from harness.phases import check_phasing, phasing_notice, sync_phasing

# a stage writing its result, with the feedback of a rejection if there is one
Generate = Callable[[str | None], None]


def record_decision_on(
    folder: ProjectFolder,
    clock: Clock,
    stage: str,
    *,
    decision: str,
    artifact_text: str,
    feedback: str | None,
) -> None:
    """Record a gate decision about `artifact_text`, with its hash."""
    record_gate_outcome(
        folder,
        GateOutcome(
            timestamp=clock.now(),
            stage=stage,
            decision=decision,
            artifact_hash=sha256_text(artifact_text),
            feedback=feedback,
            rejected_text=artifact_text if decision == "reject" else None,
        ),
    )


def check_gate_text(
    folder: ProjectFolder, stage: str, approved: str, phasing: Callable[[], str]
) -> None:
    """Raise `StageError` for an approved text that cannot be used. `phasing`
    is the configured policy, asked for only where it matters."""
    if stage == "concept":
        check_phasing(folder, approved, phasing())


def accept_gate(
    folder: ProjectFolder,
    clock: Clock,
    stage: str,
    path: Path,
    text: str,
    approved: str,
    phasing: Callable[[], str],
) -> None:
    """Write the text that was approved in place of `text` if it differs,
    update what is derived from it and record the decision."""
    if approved != text:
        folder.write_text(path, approved)
    if stage == "concept":
        sync_phasing(folder, phasing())
    decision = "approve" if approved == text else "edit"
    record_decision_on(
        folder, clock, stage, decision=decision, artifact_text=approved, feedback=None
    )


@dataclass(frozen=True)
class Approvals:
    folder: ProjectFolder
    config: HarnessConfig
    clock: Clock
    gate_io: GateIO
    on_notice: Callable[[str], None]
    archive: SpecArchive

    def stage_is_approved(self, stage: str, path: Path) -> bool:
        """A stage is complete only when its artifact was generated *and*
        approved (T-320) — not merely present on disk. A crash between
        generation and gate approval, or an artifact edited after approval,
        both fall through to `False` and re-run the gate (or the stage)."""
        return approval_state(self.folder, stage, path) in ("approve", "edit")

    def _approval_request(
        self, stage: str, path: Path, text: str, edited: list[str], last_attempt: bool
    ) -> ApprovalRequest:
        last = latest_gate_outcome(self.folder, stage)
        rejected = (
            last
            if last is not None
            and last.decision == "reject"
            and last.feedback_used
            and last.increment in (None, active_increment(self.folder))
            else None
        )
        return ApprovalRequest(
            text=text,
            stage=stage,
            path=path,
            second_attempt=rejected is not None,
            feedback=rejected.feedback if rejected else None,
            rejected_text=rejected.rejected_text if rejected else None,
            replaced_edits=tuple(edited),
            last_attempt=last_attempt,
        )

    def _apply_gate_to_file(
        self, stage: str, path: Path, policy: GatePolicy, *, last_attempt: bool = False
    ) -> None:
        text = self.folder.read_text(path) or ""
        edited = edited_before_rerun(self.folder, stage)
        if edited:
            # an edit of theirs was replaced: the user decides, also where the
            # gate would approve on its own (PBH-78)
            self.on_notice(
                f"before you approve the new {stage} result: {'; '.join(edited)}. It is not "
                "part of the new result"
            )
            policy = "interactive"
        phasing = self.config.implementation.phasing
        if stage == "concept" and phasing != "single" and (unsaid := phasing_notice(text)):
            self.on_notice(unsaid)
        try:
            approved = apply_gate(
                self._approval_request(stage, path, text, edited, last_attempt),
                policy=policy,
                io=self.gate_io,
            )
        except GateRejected as exc:
            record_decision_on(
                self.folder,
                self.clock,
                stage,
                decision="reject",
                artifact_text=text,
                feedback=str(exc),
            )
            raise

        check_gate_text(self.folder, stage, approved, lambda: phasing)
        accept_gate(self.folder, self.clock, stage, path, text, approved, lambda: phasing)

    def ensure_stage_gated(
        self,
        stage: str,
        path: Path,
        policy: GatePolicy | Callable[[], GatePolicy],
        generate: Callable[[str | None], None],
        before_gate: Callable[[], None] = lambda: None,
    ) -> None:
        """Ensure `stage`'s artifact exists, generating it if not (T-320). If
        it is not yet approved against its *current* content — never gated,
        or edited by hand since the last approval — apply the gate directly
        to what is already on disk, without regenerating. Only a rejection
        triggers regeneration with its feedback, also one recorded by
        `harness gate` or by an earlier run (PBH-37), and only once: a second
        rejection in the same run propagates and halts it (bounded, no
        thrashing)."""
        feedback = self.rejection_feedback(stage)
        if stage in unfinished_stages(self.folder):
            # an interrupted regeneration keeps its feedback
            self.archive.set_aside_partial_output(stage)
        elif feedback is not None and path.is_file():
            rejected = latest_gate_outcome(self.folder, stage)
            if rejected is not None and edited_since(self.folder, stage, path, rejected):
                feedback = None  # edited since: the user's version is gated
                self._keep_derived_edit(stage, rejected)
        if feedback is not None or not path.exists():
            self.generate_stage(stage, generate, feedback)
        before_gate()
        if self.stage_is_approved(stage, path):
            return
        # a callable policy is resolved *after* generation (the survey's
        # gate depends on what the survey found)
        resolve = policy if callable(policy) else (lambda: policy)
        try:
            self._apply_gate_to_file(stage, path, resolve())
        except GateRejected as exc:
            self.generate_stage(stage, generate, str(exc))
            before_gate()
            self._apply_gate_to_file(stage, path, resolve(), last_attempt=True)

    def _keep_derived_edit(self, stage: str, rejected: GateOutcome) -> None:
        """`checks.yaml` and `phasing.yaml` are written from the approved
        text, so an edit to them does not last: keep a copy and say so."""
        artifacts = stage_artifacts(self.folder).get(stage)
        if artifacts is None or rejected.files is None:
            return
        path, source = artifacts.derived_from_gate, artifacts.gate.name
        if path is None:
            return
        name = path.relative_to(self.folder.root).as_posix()
        if stage_files(self.folder, stage).get(name) == rejected.files.get(name):
            return
        if not path.is_file():
            return
        version = f"edited-{archive_stamp(self.clock.now(), microseconds=True)}"
        target = self.folder.spec_invalidated_dir / version / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        self.on_notice(
            f"{name} is written from {source}, so your change to it does not last: make it "
            f"in {source}. A copy is in spec/.invalidated/{version}/"
        )

    def settle_concept_change(self, regenerate_guidelines: Generate) -> None:
        """PBH-47: ask before the concept is changed. A rejection keeps the
        concept and has the guidelines adapted to it."""
        change = read_change(self.folder)
        if change is None:
            return
        concept = self.folder.read_text(self.folder.spec_concept_md) or ""
        if change.base != concept_hash(concept):
            drop_change(self.folder)  # proposed for a concept that has changed since
            return
        if change.rejected:
            if not change.adapted:  # an earlier rewrite was interrupted
                self.generate_stage("guidelines", regenerate_guidelines, None)
            return
        shown = approval_text(concept, change)
        phasing = self.config.implementation.phasing
        try:
            request = ApprovalRequest(
                text=shown,
                stage="concept",
                path=self.folder.spec_concept_md,
                change_reason=f"Conflict: {change.conflict}\nResolution: {change.resolution}",
                approved_before=concept,
            )
            approved = apply_gate(request, policy=self.config.gates.concept, io=self.gate_io)
            unchanged = approved == shown
            text = change.revised_concept if unchanged else without_header(approved)
            if text.strip() == concept.strip():
                raise GateRejected("the change was edited away")
            try:
                check_phasing(self.folder, text, phasing)
            except StageError as exc:
                if not unchanged:
                    raise
                raise GateRejected(f"the proposed concept cannot be used: {exc}") from exc
        except GateRejected as exc:
            self._keep_concept(change, str(exc), regenerate_guidelines)
            return
        self.folder.write_text(self.folder.spec_concept_md, text)
        sync_phasing(self.folder, phasing)
        record_decision_on(
            self.folder,
            self.clock,
            "concept",
            decision="approve",
            artifact_text=text,
            feedback=None,
        )
        drop_change(self.folder)
        if not unchanged:
            # the guidelines were checked against the proposal, not this text
            self.generate_stage("guidelines", regenerate_guidelines, None)
            # that check may propose again; only an edit leads here, so the
            # user ends it by approving or rejecting
            self.settle_concept_change(regenerate_guidelines)

    def _keep_concept(
        self, change: ConceptChange, reason: str, regenerate_guidelines: Generate
    ) -> None:
        instruction = keep_concept_instruction(change, reason)
        # feedback on the guidelines that led here still applies
        earlier = latest_gate_outcome(self.folder, "guidelines")
        if earlier is not None and earlier.decision == "reject" and earlier.feedback:
            instruction += f"\nAlso still to address: {earlier.feedback}"
        write_change(
            self.folder,
            change.model_copy(update={"rejected": True, "instruction": instruction}),
        )
        self.generate_stage("guidelines", regenerate_guidelines, None)

    def generate_stage(
        self, stage: str, generate: Callable[[str | None], None], feedback: str | None
    ) -> None:
        with stage_steps(self.folder, stage):
            if feedback is not None and stage == "tickets":
                self.archive.set_aside_rejected_tickets()
            generate(feedback)
        # only now is the feedback used up: an interruption above keeps it
        if feedback is not None:
            rejected = latest_gate_outcome(self.folder, stage)
            if rejected is not None and rejected.decision == "reject":
                record_gate_outcome(
                    self.folder,
                    rejected.model_copy(
                        update={"timestamp": self.clock.now(), "feedback_used": True}
                    ),
                )

    def rejection_feedback(self, stage: str) -> str | None:
        outcome = latest_gate_outcome(self.folder, stage)
        if outcome is None or outcome.decision != "reject" or outcome.feedback_used:
            return None
        if outcome.increment not in (None, active_increment(self.folder)):
            return None
        return outcome.feedback
