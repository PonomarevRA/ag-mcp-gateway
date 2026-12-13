"""Per-replica corporate metrics, structured audit and optional OTLP/HTTP export."""

import json
import re
import sys
import time
from urllib.parse import urlsplit

from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from requests import Session
from starlette.responses import Response

from .trace_context import TraceContext

_ACTIONS = frozenset({"auth", "access", "mcp", "tool", "catalog", "policy", "cluster",
                      "reconnect", "metrics", "quota", "storage"})
_OUTCOMES = frozenset({"ok", "denied", "error", "unavailable", "conflict", "limited", "unauthorized"})
_ACTOR = re.compile(r"[0-9a-f]{64}")
_BACKEND = re.compile(r"[A-Za-z0-9_-]{1,32}")
_TOOL = re.compile(r"[A-Za-z0-9_-]{1,32}\.[A-Za-z0-9_.-]+")
_PROFILE = re.compile(r"(?:production/)?[A-Za-z0-9_-]{1,32}")
_REPLICA = re.compile(r"[A-Za-z0-9_.-]{1,253}")


def _collector(endpoint: str) -> OTLPSpanExporter:
    """Require a full traces URL and keep requests on the configured collector."""
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        raise ValueError("Invalid OTLP endpoint") from None
    local = url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
    if (not url.hostname or (url.scheme != "https" and not local) or url.username is not None
            or port == 0 or url.netloc.endswith(":") or not url.path.endswith("/v1/traces")
            or any(c in endpoint for c in ("?", "#", "\\")) or not re.fullmatch(r"[!-~]+", endpoint)):
        raise ValueError("OTLP requires a secure traces endpoint without credentials or query")
    session = Session()
    # Do not let ambient proxies, netrc credentials or redirects change the sink.
    session.trust_env = False
    session.max_redirects = 0
    return OTLPSpanExporter(endpoint=endpoint, timeout=3, session=session)


def _parent(traceparent: str | None) -> Context:
    """Start an independent trace when the request lacks a valid W3C parent."""
    context = Context()
    trace = TraceContext.from_metadata({"traceparent": traceparent})
    if trace is None:
        return context
    return TraceContextTextMapPropagator().extract({"traceparent": trace.parent}, context=context)


class EnterpriseTelemetry:
    """Keep the SDK provider and Prometheus registry private to the serving replica."""

    def __init__(self, profile: str, replica: str, otlp_endpoint: str | None):
        """Start the bounded export worker only for an explicitly configured sink."""
        if not _PROFILE.fullmatch(profile) or not _REPLICA.fullmatch(replica):
            raise ValueError("Invalid telemetry identity")
        self.profile = profile
        self.replica = replica
        self.registry = CollectorRegistry()
        self.events = Counter("ag_gateway_events_total", "Completed Gateway operations.",
                              ("action", "outcome"), registry=self.registry)
        self.duration = Histogram("ag_gateway_duration_seconds", "Gateway operation duration in seconds.",
                                  ("action",), registry=self.registry)
        self.audit_failures = Counter("ag_gateway_audit_write_failures_total", "Failed stdout audit writes.",
                                      registry=self.registry)
        resource = Resource({"service.name": "ag-mcp-gateway", "service.instance.id": replica,
                             "gateway.profile": profile})
        self.provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        if otlp_endpoint is not None:
            processor = BatchSpanProcessor(_collector(otlp_endpoint), max_queue_size=2048, max_export_batch_size=256)
            self.provider.add_span_processor(processor)
        self.tracer = self.provider.get_tracer("ag-mcp-gateway.enterprise")

    def metrics(self) -> Response:
        """Expose only this instance's bounded metric families to the protected route."""
        return Response(generate_latest(self.registry),
                        headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"})

    def event(self, action: str, outcome: str, *, actor: str = "anonymous", backend: str | None = None,
              tool: str | None = None, duration: float = 0, traceparent: str | None = None,
              revision: int | None = None) -> None:
        """Record a completed operation. Supply only resolved catalog names and a pseudonymous actor."""
        action = action if isinstance(action, str) and action in _ACTIONS else "other"
        outcome = outcome if isinstance(outcome, str) and outcome in _OUTCOMES else "other"
        if type(duration) not in (int, float) or not 0 <= duration <= 86_400:
            duration = 0
        self.events.labels(action, outcome).inc()
        self.duration.labels(action).observe(duration)
        fields = {"action": action, "outcome": outcome}
        if isinstance(backend, str) and _BACKEND.fullmatch(backend):
            fields["backend"] = backend
        if isinstance(tool, str) and len(tool) <= 128 and _TOOL.fullmatch(tool):
            if backend is None or tool.partition(".")[0] == fields.get("backend"):
                fields["tool"] = tool
        if type(revision) is int and 0 <= revision < 2**63:
            fields["revision"] = revision

        end_ns = time.time_ns()
        ids = self._span(fields, traceparent, end_ns, duration)
        self._audit(fields, actor, end_ns, duration, ids)

    def _span(self, fields, traceparent, end_ns, duration):
        """Use measured elapsed seconds for the completed span, including async dispatch time."""
        span = self.tracer.start_span("gateway." + fields["action"], context=_parent(traceparent), kind=SpanKind.SERVER,
                                     attributes=fields, start_time=end_ns - int(duration * 1_000_000_000))
        if fields["outcome"] in {"error", "unavailable"}:
            span.set_status(StatusCode.ERROR)
        ids = span.get_span_context()
        span.end(end_time=end_ns)
        return ids

    def _audit(self, fields, actor, end_ns, duration, ids):
        """Keep the caller pseudonym in audit records only, correlated by the SDK span ID."""
        record = {"kind": "gateway.audit", "time_unix_nano": end_ns, "profile": self.profile,
                  "replica": self.replica, "duration_seconds": duration, **fields,
                  "actor": actor if isinstance(actor, str) and _ACTOR.fullmatch(actor) else "anonymous",
                  "trace_id": f"{ids.trace_id:032x}", "span_id": f"{ids.span_id:016x}"}
        try:
            sys.stdout.write(json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            # A completed upstream write must not become a retryable failure if logging breaks.
            self.audit_failures.inc()

    def close(self) -> None:
        """Drain pending spans and stop this provider's exporter during app shutdown."""
        self.provider.shutdown()
