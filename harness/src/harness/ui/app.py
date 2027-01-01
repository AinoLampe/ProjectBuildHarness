"""The JSON API behind the settings page (PBH-23). It has no config rules of
its own: reading, checking and writing are done by `config_store` and
`presets`.

Only local requests from the page itself are served: the `Host` and `Origin`
headers must name this server, and every API call must carry the token that
was printed at start. No key or token value is returned or logged.
"""

import contextlib
import secrets
from collections.abc import Awaitable, Callable, Generator
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

from harness import config_store, worker_client
from harness.config import load_config
from harness.config_store import Change, InvalidChanges
from harness.contracts import InterviewAnswers, InterviewRound
from harness.core.clock import SystemClock
from harness.core.errors import HarnessError
from harness.file_store import EditConflict, write_unchanged_since
from harness.folder import ProjectFolder
from harness.journal import (
    answer_questions,
    choose_proposal,
    open_escalations,
    read_increment,
    resolve_escalation,
)
from harness.lock import ProjectBusy, project_lock
from harness.models_catalog import CLAUDE_CODE_ALIASES, MODELS, newest_model
from harness.phase_activation import activate_phase
from harness.phases import next_phase
from harness.presets import (
    BACKENDS,
    PresetError,
    PresetExists,
    PresetStore,
    balanced_models,
    preset_changes,
)
from harness.stages.concept import answers_problem
from harness.ui import documents, endings, render
from harness.ui.form import form_definition
from harness.ui.progress import (
    REBUILD,
    approved_results,
    interview_history,
    missing_parts,
    project_progress,
    run_log,
)
from harness.ui.runs import Command, RunManager, RunRefused

TOKEN_HEADER = "x-harness-token"
STATIC_DIR = Path(__file__).parent / "static"
CONFIG_FILE = "harness.config.yaml"
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChangeBody(_Body):
    path: list[str]
    value: object = None
    unset: bool = False


class ChangesBody(_Body):
    changes: list[ChangeBody] = []


class DocumentBody(_Body):
    name: documents.DocumentName
    text: str
    fingerprint: str | None


class PreviewBody(ChangesBody):
    documents: list[DocumentBody] = []


class SaveBody(PreviewBody):
    fingerprint: str | None


class ApplyBody(ChangesBody):
    # None: no preset, the balanced default models
    name: str | None


class SavePresetBody(ChangesBody):
    name: str
    description: str = ""
    overwrite: bool = False


class DeleteBody(_Body):
    name: str


class StartBody(_Body):
    from_stage: str | None = None


class AnswersBody(_Body):
    id: str
    answers: InterviewAnswers


class RequestBody(_Body):
    id: str


class DiffBody(RequestBody):
    text: str


class DecisionBody(RequestBody):
    decision: Literal["approve", "edit", "reject"]
    edited_artifact: str | None = None
    feedback: str | None = None


class ResolveBody(_Body):
    ticket: str | None
    # which question this answers: a newer one is not answered by an old page
    timestamp: str
    answer: str | None = None
    choose: int | None = None
    # one per question, in their order: a proposed answer's number or a text
    answers: list[int | str] | None = None


class PhaseBody(_Body):
    phase: str


class Locked(HarnessError):  # noqa: N818 -- reads as what happened
    """Settings and input files are read-only while a run is active."""


class NotReady(HarnessError):  # noqa: N818
    def __init__(self, missing: list[str]) -> None:
        super().__init__(f"before a run can start, set up: {', '.join(missing)}")
        self.missing = missing


class Incomplete(HarnessError):  # noqa: N818
    """A reply the run would refuse; the request stays open."""


class PartialSave(HarnessError):  # noqa: N818 -- reads as what happened
    pass


class _Guard(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, *, token: str, port: int) -> None:
        super().__init__(app)
        self._token = token.encode()
        names = ("127.0.0.1", "localhost")
        self._hosts = {f"{name}:{port}" for name in names}
        if port == 80:  # browsers leave the default port out
            self._hosts |= set(names)
        self._origins = {f"http://{host}" for host in self._hosts}

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        origin = request.headers.get("origin")
        if request.headers.get("host") not in self._hosts or (
            origin is not None and origin not in self._origins
        ):
            return JSONResponse({"error": "not allowed from here"}, 403, headers=_HEADERS)
        if request.url.path.startswith("/api"):
            sent = request.headers.get(TOKEN_HEADER, "").encode()
            if not secrets.compare_digest(sent, self._token):
                return JSONResponse(
                    {"error": "open the address that `harness ui` printed"}, 401, headers=_HEADERS
                )
        response = await call_next(request)
        response.headers.update(_HEADERS)
        return response


def _error(status: int, kind: str, message: str, **extra: object) -> JSONResponse:
    return JSONResponse({"kind": kind, "error": message, **extra}, status)


def _issues(issues: object) -> list[dict[str, str]]:
    return [
        {"field": i.field, "message": i.message}
        for i in cast("list[config_store.ConfigIssue]", issues)
    ]


class _Api:
    def __init__(self, project: Path, presets: PresetStore, command: Command) -> None:
        self.project = project.resolve()
        self.path = self.project / CONFIG_FILE
        self.presets = presets
        self.runs = RunManager(self.project, command)

    @contextlib.contextmanager
    def unlocked(self) -> Generator[None]:
        """Held while something a run reads is written, so none starts meanwhile."""
        reason = "a run is active; settings and input files can be changed when it has ended"
        if self.runs.running:
            raise Locked(reason)
        try:
            with project_lock(self.project, "harness ui, saving"):
                yield
        except ProjectBusy as busy:
            raise Locked(f"{reason} ({busy})") from busy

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
        fields: dict[str, object] = {"decision": body.decision}
        if body.decision == "reject":
            if not (body.feedback or "").strip():
                raise Incomplete("a rejection needs feedback")
            fields["feedback"] = body.feedback
        elif body.decision == "edit":
            edited = body.edited_artifact or ""
            if not edited.strip():
                raise Incomplete("an edit needs the changed text")
            # a text area knows only one kind of line end
            if edited.splitlines() == str(request["text"]).splitlines():
                fields["decision"] = "approve"
            else:
                fields["edited_artifact"] = edited
        self.runs.reply(body.id, "decision", fields)
        return {}

    def resolve(self, body: ResolveBody) -> object:
        if body.choose is None and body.answers is None and not (body.answer or "").strip():
            raise Incomplete("write an answer or choose a proposal")
        folder = ProjectFolder(self.project)
        with self.unlocked():
            record = next((e for e in open_escalations(folder) if e.ticket == body.ticket), None)
            if record is None or record.model_dump(mode="json")["timestamp"] != body.timestamp:
                raise RunRefused("this question has been answered already, or is out of date")
            now = SystemClock().now()
            try:
                if body.answers is not None:
                    answer_questions(folder, body.ticket, body.answers, now)
                elif body.choose is not None:
                    choose_proposal(folder, body.ticket, body.choose, now)
                else:
                    resolve_escalation(folder, body.ticket, (body.answer or "").strip(), now)
            except ValueError as exc:
                raise RunRefused(str(exc)) from exc
        return {}

    def activate(self, body: PhaseBody) -> object:
        folder = ProjectFolder(self.project)
        with self.unlocked():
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

    def stop_run(self, body: _Body) -> object:
        self.runs.stop()
        return {}

    def sent(self, body: ChangesBody) -> list[Change]:
        changes = [Change(tuple(c.path), c.value, c.unset) for c in body.changes]
        if any(not change.path for change in changes):
            raise HarnessError("a change needs the path of a field")
        return changes

    def changes(self, body: ChangesBody) -> list[Change]:
        """The changes to write: for a new file with the fields it must have."""
        changes = self.sent(body)
        if changes:
            # required by the config, unused by the harness, so never asked for
            project = config_store.load(self.path).values.get("project")
            there = cast("dict[str, object]", project if isinstance(project, dict) else {})
            given = {change.path for change in changes} | {("project", key) for key in there}
            fixed = (("root", "."), ("requirements", "requirements.md"))
            changes = [
                Change(("project", key), value)
                for key, value in fixed
                if ("project", key) not in given
            ] + changes
        return changes

    def values(self, changes: list[Change]) -> dict[str, object]:
        """What the file would set after `changes`."""
        return config_store.values_after(self.path, changes)

    def form(self) -> object:
        return form_definition()

    def models(self) -> object:
        return {
            "models": [
                {
                    "id": m.id,
                    "name": m.name,
                    "input_per_mtok_usd": m.input_per_mtok_usd,
                    "output_per_mtok_usd": m.output_per_mtok_usd,
                    "effort_levels": list(m.effort_levels),
                }
                for m in MODELS
            ],
            "aliases": list(CLAUDE_CODE_ALIASES),
            # the full name to offer for a name without a version
            "newest": {
                alias: model.id
                for alias in CLAUDE_CODE_ALIASES
                if (model := newest_model(alias)) is not None
            },
            "defaults": {
                backend: balanced_models(backend).config["models"] for backend in BACKENDS
            },
        }

    def config(self) -> object:
        document = config_store.load(self.path)
        return {
            "project": str(self.project),
            "exists": document.exists,
            "fingerprint": document.fingerprint,
            "values": document.values,
            "effective": document.effective,
            "issues": _issues(document.issues),
            "yaml_error": document.yaml_error,
            "locked": self.runs.holder(),
        }

    def validate(self, body: ChangesBody) -> object:
        return {"issues": _issues(config_store.preview(self.path, self.changes(body)).issues)}

    def edits(self, body: PreviewBody) -> list[documents.Edit]:
        return [documents.Edit(d.name, d.text, d.fingerprint) for d in body.documents]

    def documents(self) -> object:
        increment = read_increment(ProjectFolder(self.project))
        return {
            "documents": [asdict(documents.load(self.project, n)) for n in documents.NAMES],
            "increment": increment.id if increment else None,
        }

    def preview(self, body: PreviewBody) -> object:
        """What saving would change. Writes nothing."""
        diff, issues = "", []
        if body.changes:
            result = config_store.preview(self.path, self.changes(body))
            diff, issues = result.diff, _issues(result.issues)
        edits = self.edits(body)
        texts = [(e.name, documents.diff(self.project, e)) for e in edits]
        return {
            "diff": diff,
            "issues": issues,
            "documents": [{"name": name, "diff": text} for name, text in texts if text],
            "new_increment": any(documents.starts_new_increment(self.project, e) for e in edits),
        }

    def save(self, body: SaveBody) -> object:
        with self.unlocked():
            return self._save(body)

    def _save(self, body: SaveBody) -> object:
        # every file is checked before the first one is written
        edits = self.edits(body)
        contents = [(e, documents.new_content(self.project, e)) for e in edits]
        result: dict[str, object] = {}
        if body.changes:
            changes = self.changes(body)
            result["fingerprint"] = config_store.save(self.path, changes, body.fingerprint)
        for edit, content in contents:
            if content is not None:
                path = documents.path_of(self.project, edit.name)
                try:
                    write_unchanged_since(path, content, edit.expected)
                except (HarnessError, OSError) as exc:
                    if not result:
                        raise
                    raise PartialSave(
                        f"the settings were saved, but not {path.name}: {exc}"
                    ) from exc
        return result

    def list_presets(self) -> object:
        presets, broken = self.presets.list()
        return {
            "presets": [
                {"name": p.name, "description": p.description, "builtin": p.builtin}
                for p in presets
            ],
            "broken": [{"file": b.file, "message": b.message} for b in broken],
        }

    def apply_preset(self, body: ApplyBody) -> object:
        """The page's changes after applying a preset: the preset replaces the
        sections it contains, pending changes elsewhere stay. Writes nothing."""
        if body.name is None:
            runtime = self.values(self.sent(body)).get("runtime")
            backend = cast("dict[str, object]", runtime if isinstance(runtime, dict) else {})
            preset = balanced_models(str(backend.get("backend", "api")))
        else:
            preset = self.presets.get(body.name)
        kept = [c for c in self.sent(body) if c.path[0] not in preset.config]
        result = kept + preset_changes(preset, self.values([]))
        return {
            "sections": list(preset.config),
            "changes": [
                {"path": list(c.path), "unset": True}
                if c.unset
                else {"path": list(c.path), "value": c.value}
                for c in result
            ],
        }

    def save_preset(self, body: SavePresetBody) -> object:
        with self.unlocked():
            config = self.values(self.changes(body))
            preset = self.presets.save(
                body.name, body.description, config, overwrite=body.overwrite
            )
        return {"name": preset.name}

    def delete_preset(self, body: DeleteBody) -> object:
        with self.unlocked():
            self.presets.delete(body.name)
        return {}


_Endpoint = Callable[[Request], Awaitable[Response]]


def _get(handler: Callable[[], object]) -> _Endpoint:
    async def call(_: Request) -> object:
        return await run_in_threadpool(handler)

    return _answer(call)


def _post[B: _Body](handler: Callable[[B], object], body_type: type[B]) -> _Endpoint:
    async def call(request: Request) -> object:
        body = body_type.model_validate_json(await request.body())
        return await run_in_threadpool(handler, body)

    return _answer(call)


def _answer(call: Callable[[Request], Awaitable[object]]) -> _Endpoint:
    """The JSON answer of `call`, or what went wrong as a status and message."""

    async def endpoint(request: Request) -> Response:
        try:
            return JSONResponse(await call(request))
        except ValidationError:
            return _error(400, "request", "the request is not understood")
        except InvalidChanges as exc:
            return _error(422, "invalid", str(exc), issues=_issues(exc.issues))
        except EditConflict as exc:
            return _error(409, "conflict", str(exc))
        except Locked as exc:
            return _error(423, "locked", str(exc))
        except Incomplete as exc:
            return _error(422, "incomplete", str(exc))
        except RunRefused as exc:
            return _error(409, "run", str(exc))
        except NotReady as exc:
            return _error(422, "not_ready", str(exc), missing=exc.missing)
        except PartialSave as exc:
            return _error(409, "partial", str(exc))
        except PresetExists as exc:
            return _error(409, "exists", str(exc))
        except PresetError as exc:
            return _error(400, "preset", str(exc))
        except (HarnessError, OSError) as exc:
            return _error(422, "config", str(exc))

    return endpoint


async def _index(_: Request) -> Response:
    return FileResponse(STATIC_DIR / "index.html")


def create_app(
    project: Path,
    *,
    token: str,
    port: int,
    presets: PresetStore | None = None,
    worker: Command | None = None,
) -> Starlette:
    api = _Api(
        project,
        presets if presets is not None else PresetStore(),
        worker or worker_client.worker_command,
    )
    routes = [
        Route("/api/run", _get(api.run_state)),
        Route("/api/run/start", _post(api.start_run, StartBody), methods=["POST"]),
        Route("/api/run/answers", _post(api.answer, AnswersBody), methods=["POST"]),
        Route("/api/run/interview", _get(api.interview)),
        Route("/api/run/log", _get(api.run_log)),
        Route("/api/run/approval", _post(api.approval, RequestBody), methods=["POST"]),
        Route("/api/run/approval/diff", _post(api.approval_diff, DiffBody), methods=["POST"]),
        Route("/api/run/decision", _post(api.decide, DecisionBody), methods=["POST"]),
        Route("/api/run/approved", _get(api.approved)),
        Route("/api/run/resolve", _post(api.resolve, ResolveBody), methods=["POST"]),
        Route("/api/run/phase", _post(api.activate, PhaseBody), methods=["POST"]),
        Route("/api/run/stop", _post(api.stop_run, _Body), methods=["POST"]),
        Route("/", _index),
        Route("/api/form", _get(api.form)),
        Route("/api/models", _get(api.models)),
        Route("/api/config", _get(api.config)),
        Route("/api/config/validate", _post(api.validate, ChangesBody), methods=["POST"]),
        Route("/api/documents", _get(api.documents)),
        Route("/api/preview", _post(api.preview, PreviewBody), methods=["POST"]),
        Route("/api/save", _post(api.save, SaveBody), methods=["POST"]),
        Route("/api/presets", _get(api.list_presets)),
        Route("/api/presets/apply", _post(api.apply_preset, ApplyBody), methods=["POST"]),
        Route("/api/presets/save", _post(api.save_preset, SavePresetBody), methods=["POST"]),
        Route("/api/presets/delete", _post(api.delete_preset, DeleteBody), methods=["POST"]),
        Mount("/static", StaticFiles(directory=STATIC_DIR)),
    ]
    app = Starlette(routes=routes, middleware=[Middleware(_Guard, token=token, port=port)])
    app.state.runs = api.runs
    return app
