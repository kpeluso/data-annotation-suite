"""Observability: JSON logs with correlation ids, Prometheus metrics, OpenTelemetry traces.
OTLP export is enabled only when OTEL_EXPORTER_OTLP_ENDPOINT is set (otherwise spans are no-ops)."""
import contextvars
import json
import logging
import sys
import time
from contextlib import contextmanager

from opentelemetry import trace
from prometheus_client import Counter, Gauge, Histogram

from .config import get_settings

correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("correlation_id", default=None)

HTTP_REQUESTS = Counter("das_http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram("das_http_request_seconds", "HTTP request latency", ["method", "route"])
WORKFLOW_RUNS = Counter("das_workflow_runs_total", "DBOS workflow executions", ["workflow", "outcome"])
WORKFLOW_SECONDS = Histogram("das_workflow_seconds", "DBOS workflow duration", ["workflow"], buckets=(.05, .1, .5, 1, 5, 15, 60, 300))
NATS_MESSAGES = Counter("das_nats_messages_total", "NATS messages handled", ["consumer", "subject", "outcome"])
OUTBOX_PUBLISHED = Counter("das_outbox_published_total", "Outbox events relayed to NATS", ["subject"])
OUTBOX_PENDING = Gauge("das_outbox_pending", "Outbox events waiting for relay")
TRANSCODE_JOBS = Counter("das_transcode_jobs_total", "Transcode jobs", ["outcome"])
TRANSCODE_SECONDS = Histogram("das_transcode_seconds", "Transcode duration", buckets=(1, 5, 15, 30, 60, 120, 300, 900, 1800))
MODEL_CALLS = Counter("das_model_calls_total", "Machine reviewer executions", ["reviewer", "outcome"])
MODEL_SECONDS = Histogram("das_model_call_seconds", "Machine reviewer duration", ["reviewer"])
EXPORT_JOBS = Counter("das_export_jobs_total", "Export jobs", ["format", "outcome"])
EPISODE_TRANSITIONS = Counter("das_episode_transitions_total", "Episode state transitions", ["to_state"])
AUTH_EVENTS = Counter("das_auth_events_total", "Auth events", ["event"])


class JsonFormatter(logging.Formatter):
    def format(self, record):
        d = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"), "level": record.levelname, "logger": record.name,
             "msg": record.getMessage(), "service": get_settings().otel_service_name}
        cid = correlation_id.get()
        if cid:
            d["correlation_id"] = cid
        ctx = trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid:
            d["trace_id"] = format(ctx.trace_id, "032x")
            d["span_id"] = format(ctx.span_id, "016x")
        for k in ("episode_id", "batch_id", "workflow", "subject"):
            if hasattr(record, k):
                d[k] = getattr(record, k)
        if record.exc_info:
            d["exc"] = self.formatException(record.exc_info)
        return json.dumps(d)


_configured = False


def setup(service: str) -> None:
    global _configured
    if _configured:
        return
    _configured = True
    s = get_settings()
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(s.log_level)
    for noisy in ("botocore", "boto3", "urllib3", "httpx", "nats", "s3transfer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if s.otel_exporter_otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        provider = TracerProvider(resource=Resource.create({"service.name": f"{s.otel_service_name}-{service}",
                                                            "deployment.environment": s.app_env}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=s.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces")))
        trace.set_tracer_provider(provider)
        try:
            from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

            from .db import get_engine
            SQLAlchemyInstrumentor().instrument(engine=get_engine())
        except Exception:  # pragma: no cover
            logging.getLogger("das.obs").warning("sqlalchemy instrumentation unavailable")


tracer = trace.get_tracer("das")


@contextmanager
def span(name: str, cid: str | None = None, **attrs):
    """Span + correlation id scope. `cid` is the episode correlation id carried across API, NATS and workflows."""
    token = correlation_id.set(cid) if cid else None
    with tracer.start_as_current_span(name) as sp:
        if cid:
            sp.set_attribute("das.correlation_id", cid)
        for k, v in attrs.items():
            if v is not None:
                sp.set_attribute(f"das.{k}", str(v))
        try:
            yield sp
        except Exception as e:
            sp.record_exception(e)
            raise
        finally:
            if token is not None:
                correlation_id.reset(token)


@contextmanager
def timed(hist, *labels):
    t0 = time.monotonic()
    try:
        yield
    finally:
        (hist.labels(*labels) if labels else hist).observe(time.monotonic() - t0)
