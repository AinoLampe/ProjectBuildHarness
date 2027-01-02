"""Only local requests from the page itself are served: the `Host` and `Origin`
headers must name this server, and every API call must carry the token that was
printed at start."""

import secrets

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

TOKEN_HEADER = "x-harness-token"
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class Guard(BaseHTTPMiddleware):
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
