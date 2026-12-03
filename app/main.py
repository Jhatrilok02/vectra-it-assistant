"""FastAPI application: request IDs, size limits, consistent error bodies, no stack traces."""
from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api import admin, routes
from app.config import get_settings, production_config_errors
from app.logging_config import configure_logging

settings = get_settings()
configure_logging(settings.log_level)
log = logging.getLogger("app")

IS_PRODUCTION = settings.environment == "production"
if IS_PRODUCTION and (errors := production_config_errors(settings)):
    # Fail at startup rather than serve 3,000 staff with an unsafe configuration.
    raise RuntimeError("Refusing to start in production: " + "; ".join(errors))

def _auto_ingest() -> None:
    """Hosted demo: migrate and ingest in the background so the port opens at once.
    Idempotent: unchanged chunks are not re-embedded on later restarts."""
    try:
        from app.database.connection import init_db
        from app.ingestion.loader import run_ingestion
        from app.retrieval.embeddings import OpenAIEmbedder

        init_db()
        m = run_ingestion(OpenAIEmbedder(settings))
        log.info("auto_ingest_done", extra={"manifest": m.as_dict()})
    except Exception as exc:  # noqa: BLE001
        log.error("auto_ingest_failed", extra={"exc_type": type(exc).__name__, "error": str(exc)[:300]})


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Load the PII NER model before serving, so the first employee does not wait for it.
    from app.guardrails.pii_detector import pii_engine_status

    log.info("startup", extra={"environment": settings.environment, "auth_mode": settings.auth_mode,
                               "pii_engine": pii_engine_status()})
    if settings.auto_ingest:
        import threading

        threading.Thread(target=_auto_ingest, name="auto-ingest", daemon=True).start()
    yield
    from app.database.repositories import flush_audit

    flush_audit(timeout_s=5)


app = FastAPI(
    lifespan=lifespan,
    title="Vectra IT Knowledge Assistant",
    version="1.1.0",
    docs_url=None if IS_PRODUCTION else "/docs",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
    redoc_url=None,
)
_RID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _error(status: int, error: str, message, request: Request) -> JSONResponse:
    rid = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=status,
        content={"error": error, "message": message, "request_id": rid},
        headers={"X-Request-ID": rid} if rid else None,
    )


@app.middleware("http")
async def request_context(request: Request, call_next):
    incoming = request.headers.get("x-request-id", "")
    request.state.request_id = incoming if _RID.match(incoming) else uuid.uuid4().hex
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > settings.max_request_bytes:
        return _error(413, "payload_too_large", "Request body is too large.", request)
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.state.request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    resp = _error(exc.status_code, "http_error", exc.detail, request)
    if exc.headers:
        resp.headers.update(exc.headers)
    return resp


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Do not echo the submitted input back (it may contain PII).
    fields = [".".join(str(p) for p in e["loc"]) + f": {e['msg']}" for e in exc.errors()]
    return _error(422, "invalid_request", fields, request)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.error("unhandled_error", extra={"request_id": getattr(request.state, "request_id", None),
                                        "exc_type": type(exc).__name__})
    return _error(500, "internal_error", "Something went wrong. Please raise an IT support ticket.", request)


class BodySizeLimitMiddleware:
    """Caps the bytes actually received, so chunked uploads without Content-Length are
    limited too. The body (at most max_bytes, 8 KB by default) is buffered here and
    replayed to the app; an oversized body gets a 413 without reaching any handler."""

    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        chunks, size, more = [], 0, True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            size += len(body)
            if size > self.max_bytes:
                rid = uuid.uuid4().hex
                resp = JSONResponse(
                    status_code=413,
                    content={"error": "payload_too_large", "message": "Request body is too large.", "request_id": rid},
                    headers={"X-Request-ID": rid},
                )
                return await resp(scope, receive, send)
            chunks.append(body)
            more = message.get("more_body", False)
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
if settings.allowed_origins:
    from fastapi.middleware.cors import CORSMiddleware

    # Added last = outermost, so 413/429/500 responses carry CORS headers too and the
    # browser shows the real error instead of a CORS failure.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["content-type", "authorization", "x-request-id"],
        expose_headers=["x-request-id", "retry-after"],
        max_age=600,
    )
app.include_router(routes.router)
app.include_router(admin.router)
