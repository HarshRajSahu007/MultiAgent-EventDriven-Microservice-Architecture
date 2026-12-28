"""What every service needs from its web layer: request IDs, size limits,
one error format, metrics, health checks and well-behaved streams."""

import logging
import random
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from uuid import uuid4

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import start_http_server

from common.config import env, is_dev
from common.telemetry import LATENCY, REQUESTS, log, request_id, setup_logging

REQUEST_ID = re.compile(r"[0-9a-f]{32}")
# The API only ever returns data, so browsers are told to run and load nothing.
BROWSER_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"strict-transport-security", b"max-age=31536000"),
]
LOAD_NOTHING = (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'")
# Kubernetes chooses a pod once per connection, not once per request, and services reuse
# their connections. So a new pod would stand idle next to an overloaded one. Closing one
# connection in fifty, and every connection that carried a long answer, spreads the work
# within seconds.
CLOSE_ONE_IN = 50
CLOSE = (b"connection", b"close")
# Someone who opens an answer and never reads it must not keep a place for ever.
MAX_ANSWER_SECONDS = float(env("MAX_ANSWER_SECONDS", "180"))


class ApiError(Exception):
    """An error the caller may see. Anything else becomes a plain 500."""

    def __init__(self, status: int, code: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retry_after = retry_after


def error_response(status: int, code: str, message: str, retry_after: float | None = None, **more):
    headers = {"Retry-After": str(max(1, round(retry_after)))} if retry_after else None
    body = {"code": code, "message": message, "request_id": request_id.get(), **more}
    return JSONResponse({"error": body}, status, headers)


class RequestContext:
    """Gives each request an ID, caps its size, and records one log line and one metric.

    This is plain ASGI and not Starlette's BaseHTTPMiddleware, which puts an extra
    task and queue between the app and the client. That gets in the way of
    streaming, and of noticing that a client has hung up.
    """

    def __init__(self, app, service: str, max_body: int, public: bool):
        self.app, self.service, self.max_body, self.public = app, service, max_body, public

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope["headers"])
        # The gateway always makes a new ID. Internal services accept the one
        # they are given, but only if it looks like an ID and nothing else.
        given = headers.get(b"x-request-id", b"").decode("latin-1")
        keep = not self.public and REQUEST_ID.fullmatch(given)
        request_id.set(given if keep else uuid4().hex)

        received, status, started = 0, 500, time.perf_counter()

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.max_body:
                raise HTTPException(413, "Request body is too large")
            return message

        async def tracking_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"].append((b"x-request-id", request_id.get().encode()))
                if self.public:
                    message["headers"] += BROWSER_HEADERS
                    if scope["path"] != "/docs":
                        message["headers"].append(LOAD_NOTHING)
                elif random.randrange(CLOSE_ONE_IN) == 0:
                    message["headers"].append(CLOSE)
            await send(message)

        try:
            declared = headers.get(b"content-length", b"0")
            if declared.isdigit() and int(declared) > self.max_body:
                too_large = error_response(413, "too_large", "Request body is too large")
                await too_large(scope, receive, tracking_send)
            else:
                await self.app(scope, limited_receive, tracking_send)
        finally:
            # Use the route template, never the raw path: /conversations/{id} is one
            # time series, while one series per ID would fill Prometheus up.
            route = getattr(scope.get("route"), "path", "unmatched")
            seconds = time.perf_counter() - started
            if route not in ("/healthz", "/readyz"):
                REQUESTS.labels(self.service, route, status).inc()
                LATENCY.labels(self.service, route).observe(seconds)
                log("request", route=route, status=status, ms=round(seconds * 1000, 1))


class ClosingStream(StreamingResponse):
    """A stream that closes its source as soon as the client is gone.

    Without this, a generator is only closed when Python happens to collect it.
    Here that matters: closing the source travels back through every service and
    stops the AI call, and tokens nobody will read are tokens you still pay for.
    """

    def __init__(self, source: AsyncGenerator[str], media_type: str):
        headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no", "Connection": "close"}
        super().__init__(source, media_type=media_type, headers=headers)
        self.source = source

    async def stream_response(self, send) -> None:
        try:
            with anyio.move_on_after(MAX_ANSWER_SECONDS):
                await super().stream_response(send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.source.aclose()


def create_app(
    service: str,
    *,
    lifespan,
    ready: Callable[[], Awaitable[None]] | None = None,
    max_body: int = 64 * 1024,
    public: bool = False,
) -> FastAPI:
    setup_logging(service)
    # Interactive API docs are handy on a laptop and a map for attackers in production.
    docs = {"docs_url": "/docs" if is_dev() and public else None, "redoc_url": None}
    openapi = "/openapi.json" if is_dev() and public else None
    app = FastAPI(title=service, lifespan=lifespan, openapi_url=openapi, **docs)
    app.add_middleware(RequestContext, service=service, max_body=max_body, public=public)

    @app.exception_handler(ApiError)
    async def known_error(_: Request, exc: ApiError):
        return error_response(exc.status, exc.code, exc.message, exc.retry_after)

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        return error_response(exc.status_code, "http_error", str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        # FastAPI's own handler repeats the rejected value, which may be a password.
        fields = [".".join(str(p) for p in e["loc"][1:]) + ": " + e["msg"] for e in exc.errors()]
        return error_response(422, "invalid_request", "Request is not valid", fields=fields)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception):
        log("unhandled_error", level=logging.ERROR, exc_info=True)
        return error_response(500, "internal_error", "Something went wrong on our side")

    @app.get("/healthz", include_in_schema=False)
    async def alive():
        """Liveness: the process responds. Never checks dependencies, because
        restarting this pod does not repair a broken database."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def is_ready():
        """Readiness: take this pod out of rotation while something it needs is down."""
        if ready:
            try:
                await ready()
            except Exception as exc:
                return JSONResponse({"status": "not ready", "why": type(exc).__name__}, 503)
        return {"status": "ready"}

    # Metrics get their own port, so the public route can never expose them.
    if port := int(env("METRICS_PORT", "9000")):
        start_http_server(port)
    return app
