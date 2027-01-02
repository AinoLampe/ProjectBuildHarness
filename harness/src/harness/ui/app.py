"""The web app of `harness ui`: the page and the JSON API behind it (PBH-23).
The API has no config rules of its own: reading, checking and writing are
done by `config_store` and `presets`.

`run_api` and `settings_api` hold the two parts of the API, `guard` what is
served to whom. No key or token value is returned or logged.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from harness import worker_client
from harness.presets import PresetStore
from harness.ui.bodies import (
    AnswersBody,
    ApplyBody,
    Body,
    ChangesBody,
    DecisionBody,
    DeleteBody,
    DiffBody,
    PhaseBody,
    PreviewBody,
    RequestBody,
    ResolveBody,
    SaveBody,
    SavePresetBody,
    StartBody,
)
from harness.ui.failures import response_for
from harness.ui.guard import TOKEN_HEADER, Guard
from harness.ui.run_api import RunApi
from harness.ui.runs import Command, RunManager
from harness.ui.settings_api import SettingsApi

__all__ = ["TOKEN_HEADER", "create_app"]
STATIC_DIR = Path(__file__).parent / "static"


_Endpoint = Callable[[Request], Awaitable[Response]]


def _get(handler: Callable[[], object]) -> _Endpoint:
    async def call(_: Request) -> object:
        return await run_in_threadpool(handler)

    return _answer(call)


def _post[B: Body](handler: Callable[[B], object], body_type: type[B]) -> _Endpoint:
    async def call(request: Request) -> object:
        body = body_type.model_validate_json(await request.body())
        return await run_in_threadpool(handler, body)

    return _answer(call)


def _answer(call: Callable[[Request], Awaitable[object]]) -> _Endpoint:
    """The JSON answer of `call`, or what went wrong as a status and message."""

    async def endpoint(request: Request) -> Response:
        try:
            return JSONResponse(await call(request))
        except Exception as exc:
            response = response_for(exc)
            if response is None:
                raise
            return response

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
    project = project.resolve()
    runs = RunManager(project, worker or worker_client.worker_command)
    run = RunApi(project, runs)
    settings = SettingsApi(project, presets if presets is not None else PresetStore(), runs)
    routes = [
        Route("/api/run", _get(run.run_state)),
        Route("/api/run/start", _post(run.start_run, StartBody), methods=["POST"]),
        Route("/api/run/answers", _post(run.answer, AnswersBody), methods=["POST"]),
        Route("/api/run/interview", _get(run.interview)),
        Route("/api/run/log", _get(run.run_log)),
        Route("/api/run/approval", _post(run.approval, RequestBody), methods=["POST"]),
        Route("/api/run/approval/diff", _post(run.approval_diff, DiffBody), methods=["POST"]),
        Route("/api/run/decision", _post(run.decide, DecisionBody), methods=["POST"]),
        Route("/api/run/approved", _get(run.approved)),
        Route("/api/run/resolve", _post(run.resolve, ResolveBody), methods=["POST"]),
        Route("/api/run/phase", _post(run.activate, PhaseBody), methods=["POST"]),
        Route("/api/run/stop", _post(run.stop_run, Body), methods=["POST"]),
        Route("/", _index),
        Route("/api/form", _get(settings.form)),
        Route("/api/models", _get(settings.models)),
        Route("/api/config", _get(settings.config)),
        Route("/api/config/validate", _post(settings.validate, ChangesBody), methods=["POST"]),
        Route("/api/documents", _get(settings.documents)),
        Route("/api/preview", _post(settings.preview, PreviewBody), methods=["POST"]),
        Route("/api/save", _post(settings.save, SaveBody), methods=["POST"]),
        Route("/api/presets", _get(settings.list_presets)),
        Route("/api/presets/apply", _post(settings.apply_preset, ApplyBody), methods=["POST"]),
        Route("/api/presets/save", _post(settings.save_preset, SavePresetBody), methods=["POST"]),
        Route("/api/presets/delete", _post(settings.delete_preset, DeleteBody), methods=["POST"]),
        Mount("/static", StaticFiles(directory=STATIC_DIR)),
    ]
    app = Starlette(routes=routes, middleware=[Middleware(Guard, token=token, port=port)])
    app.state.runs = runs
    return app
