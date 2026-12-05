"""FastAPI application. Run: uvicorn das.api.main:app"""
import logging
import time
import uuid
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from .. import obs, ratelimit, storage
from ..config import get_settings
from ..db import get_engine
from ..emailer import email_mode
from ..errors import ServiceError
from ..statemachine import TransitionError
from . import admin, agents, auth, episodes, qa, work

log = logging.getLogger("das.api")


def create_app() -> FastAPI:
    s = get_settings()
    obs.setup("api")
    problems = s.validate_for_production()
    if problems:
        raise RuntimeError("configuration errors: " + "; ".join(problems))
    app = FastAPI(title="Robotics Data Annotation & QA Platform", version="0.1.0",
                  docs_url=None if s.is_prod else "/api/docs", redoc_url=None, openapi_url=None if s.is_prod else "/api/openapi.json")
    for r in (auth.router, admin.router, episodes.router, work.router, qa.router, agents.router):
        app.include_router(r)
    allowed_origin = urlparse(s.app_base_url)
    allowed = {(allowed_origin.scheme, allowed_origin.netloc)}
    if not s.is_prod and allowed_origin.hostname in ("localhost", "127.0.0.1"):   # dev convenience: both loopback spellings
        port = f":{allowed_origin.port}" if allowed_origin.port else ""
        allowed |= {(allowed_origin.scheme, h + port) for h in ("localhost", "127.0.0.1")}

    @app.middleware("http")
    async def guard_and_observe(request: Request, call_next):
        # CSRF defence in depth (cookies are SameSite=Lax): state-changing requests must come from our own origin
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin:
                o = urlparse(origin)
                if (o.scheme, o.netloc) not in allowed:
                    return JSONResponse({"code": "bad_origin", "message": "cross-origin request refused"}, status_code=403)
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        token = obs.correlation_id.set(rid)
        t0 = time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-Id"] = rid
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            if request.url.path.startswith("/api/") and "Cache-Control" not in response.headers:
                response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            obs.HTTP_REQUESTS.labels(request.method, route, str(status)).inc()
            obs.HTTP_LATENCY.labels(request.method, route).observe(time.monotonic() - t0)
            if not route.startswith(("/healthz", "/readyz", "/metrics")):
                log.info("%s %s -> %s (%.0f ms)", request.method, request.url.path, status, (time.monotonic() - t0) * 1000)
            obs.correlation_id.reset(token)

    @app.exception_handler(ServiceError)
    async def service_error(_, e: ServiceError):
        return JSONResponse({"code": e.code, "message": e.message, "details": e.details}, status_code=e.status)

    @app.exception_handler(TransitionError)
    async def transition_error(_, e: TransitionError):
        return JSONResponse({"code": "invalid_transition", "message": str(e), "details": None}, status_code=409)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_, e: RequestValidationError):
        errs = [{"field": ".".join(str(x) for x in err["loc"][1:]), "message": err["msg"]} for err in e.errors()]
        return JSONResponse({"code": "invalid_request", "message": "the request is invalid", "details": {"errors": errs}}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(_, e: Exception):
        log.exception("unhandled error")
        return JSONResponse({"code": "internal_error", "message": "an unexpected error occurred", "details": None}, status_code=500)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        checks = {}
        try:
            with get_engine().connect() as c:
                c.execute(text("select 1"))
            checks["postgres"] = True
        except Exception:
            checks["postgres"] = False
        checks["redis"] = ratelimit.redis_ok()
        checks["object_storage"] = storage.storage_ok()
        ok = checks["postgres"] and checks["object_storage"]  # redis degrades gracefully (in-memory rate limits)
        return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks, "email_mode": email_mode()}, status_code=200 if ok else 503)

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        if not s.metrics_enabled:
            return Response(status_code=404)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz,metrics")
    except Exception:  # pragma: no cover
        log.warning("fastapi otel instrumentation unavailable")
    return app


app = create_app()
