"""The API of the run page: starting and watching a run, and answering it."""

from pathlib import Path
from typing import Any

from harness.config import load_config
from harness.contracts import InterviewRound
from harness.core.clock import SystemClock
from harness.folder import ProjectFolder
from harness.gates import checked_response
from harness.journal import (
    answer_escalation,
    open_escalations,
)
from harness.phase_activation import activate_phase
from harness.phases import next_phase
from harness.stages.interview import answers_problem
from harness.ui import endings, render
from harness.ui.bodies import (
    AnswersBody,
    Body,
    DecisionBody,
    DiffBody,
    PhaseBody,
    RequestBody,
    ResolveBody,
    StartBody,
)
from harness.ui.failures import Incomplete, NotReady
from harness.ui.progress import (
    REBUILD,
    approved_results,
    interview_history,
    missing_parts,
    project_progress,
    run_log,
)
from harness.ui.runs import RunManager, RunRefused
from harness.ui.stages import PIPELINE


class RunApi:
    def __init__(self, project: Path, runs: RunManager) -> None:
        self.project = project
        self.runs = runs

    def run_state(self) -> object:
        running = self.runs.snapshot()
        holder = self.runs.holder()
        missing = missing_parts(self.project)
        progress = project_progress(self.project)
        if (result := running["result"]) is not None and not running["running"]:
            ending = endings.describe(
                str(result.get("kind")),
                project=self.project,
                stage=result.get("stage"),
                messages=result.get("messages", []),
                progress=progress,
                missing=missing,
                holder=holder,
            )
            running["result"] = {**result, **ending}
        return {
            **running,
            "project": str(self.project),
            "holder": holder,
            "missing": missing,
            "progress": progress,
            "rebuild": REBUILD,
            "stages": [{"id": s.id, "name": s.name} for s in PIPELINE],
        }

    def run_log(self) -> object:
        return run_log(self.project)

    def start_run(self, body: StartBody) -> object:
        if body.from_stage is not None and body.from_stage not in REBUILD:
            raise RunRefused(f"there is no stage {body.from_stage!r}")
        if missing := missing_parts(self.project):
            raise NotReady(missing)
        self.runs.start(body.from_stage)
        return {}

    def answer(self, body: AnswersBody) -> object:
        request = self.runs.open_request(body.id)
        interview = InterviewRound.model_validate(request.get("round"))
        if problem := answers_problem(interview, body.answers):
            raise Incomplete(problem)
        fields = {"answers": body.answers.model_dump(mode="json")}
        self.runs.reply(body.id, "answers", fields)
        return {}

    def open_approval(self, request_id: str) -> dict[str, Any]:
        request = self.runs.open_request(request_id)
        if request["type"] != "approval":
            raise RunRefused("the run is waiting for something else")
        return request

    def approval(self, body: RequestBody) -> object:
        request = self.open_approval(body.id)
        text, rejected = str(request["text"]), request["rejected_text"]
        approved = request["approved_before"]
        return {
            "html": render.html(text),
            "diff_rejected": None if rejected is None else render.diff(rejected, text),
            "diff_approved": None if approved is None else render.diff(approved, text),
            "documents": render.tickets(self.project) if request["stage"] == "tickets" else [],
        }

    def approval_diff(self, body: DiffBody) -> object:
        """What an edit changes, to be looked at before it is approved."""
        request = self.open_approval(body.id)
        return {"diff": render.diff(str(request["text"]), body.text)}

    def decide(self, body: DecisionBody) -> object:
        request = self.open_approval(body.id)
        try:
            reply = checked_response(body.decision, body.edited_artifact or "", body.feedback)
        except ValueError as exc:
            raise Incomplete(str(exc)) from exc
        fields: dict[str, object] = {"decision": reply.decision}
        if reply.feedback is not None:
            fields["feedback"] = reply.feedback
        if reply.edited_artifact is not None:
            # a text area knows only one kind of line end
            if reply.edited_artifact.splitlines() == str(request["text"]).splitlines():
                fields["decision"] = "approve"
            else:
                fields["edited_artifact"] = reply.edited_artifact
        self.runs.reply(body.id, "decision", fields)
        return {}

    def resolve(self, body: ResolveBody) -> object:
        if body.choose is None and body.answers is None and not (body.answer or "").strip():
            raise Incomplete("write an answer or choose a proposal")
        folder = ProjectFolder(self.project)
        with self.runs.unlocked():
            record = next((e for e in open_escalations(folder) if e.ticket == body.ticket), None)
            if record is None or record.model_dump(mode="json")["timestamp"] != body.timestamp:
                raise RunRefused("this question has been answered already, or is out of date")
            now = SystemClock().now()
            try:
                answer_escalation(
                    folder,
                    body.ticket,
                    now,
                    answers=body.answers,
                    choose=body.choose,
                    text=(body.answer or "").strip(),
                )
            except ValueError as exc:
                raise RunRefused(str(exc)) from exc
        return {}

    def activate(self, body: PhaseBody) -> object:
        folder = ProjectFolder(self.project)
        with self.runs.unlocked():
            config = load_config(folder.harness_config_yaml)
            waiting = next_phase(folder)
            if waiting is None or waiting["id"] != body.phase:
                raise RunRefused("this phase is not the next one to activate")
            activate_phase(folder, config, phase=body.phase)
        return {}

    def approved(self) -> object:
        return {"results": approved_results(self.project)}

    def interview(self) -> object:
        return {"rounds": interview_history(self.project)}

    def stop_run(self, body: Body) -> object:
        self.runs.stop()
        return {}
