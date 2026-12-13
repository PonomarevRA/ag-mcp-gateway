"""Verify enterprise observability in memory without sending data to a collector."""

from hashlib import sha256
import json
from types import SimpleNamespace

import pytest
from opentelemetry import trace
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client.parser import text_string_to_metric_families
from requests import Response, Session

from gateway import enterprise_telemetry
from gateway.enterprise_telemetry import EnterpriseTelemetry


@pytest.fixture
def recorder():
    """Capture spans synchronously for deterministic privacy and parent assertions."""
    component = EnterpriseTelemetry("production/company", "gateway-0", None)
    export = InMemorySpanExporter()
    component.provider.add_span_processor(SimpleSpanProcessor(export))
    try:
        yield component, export
    finally:
        component.close()


def test_audit_correlates_with_timed_span_and_preserves_remote_parent(recorder, capsys):
    """Use a W3C header as a remote parent and keep the actor exclusively in the audit."""
    component, export = recorder
    actor = sha256(b"synthetic subject").hexdigest()
    component.event("tool", "error", actor=actor, backend="docs", tool="docs.read", revision=42,
                    duration=.125, traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01")
    line = json.loads(capsys.readouterr().out)
    span, = export.get_finished_spans()
    assert line["kind"] == "gateway.audit"
    assert line["profile"] == "production/company" and line["replica"] == "gateway-0"
    assert line["actor"] == actor and line["revision"] == 42 and line["duration_seconds"] == .125
    assert line["tool"] == "docs.read" and line["backend"] == "docs"
    assert line["time_unix_nano"] == span.end_time
    assert line["trace_id"] == f"{span.context.trace_id:032x}" == "a" * 32
    assert line["span_id"] == f"{span.context.span_id:016x}"
    assert span.parent.is_remote and span.parent.span_id == int("b" * 16, 16)
    assert span.name == "gateway.tool" and span.kind is SpanKind.SERVER
    assert span.end_time - span.start_time == 125_000_000
    assert span.status.status_code is StatusCode.ERROR
    assert actor not in span.to_json()
    assert actor not in component.metrics().body.decode()


def test_untrusted_fields_do_not_reach_any_sink(recorder, capsys):
    """Ignore invalid carriers, multiline fields, nonfinite durations and free-form text."""
    component, export = recorder
    injected = "synthetic@example.invalid\nAuthorization: Bearer synthetic"
    with component.tracer.start_as_current_span("unrelated"):
        component.event(injected, injected, actor=injected, tool="docs." + injected, backend=injected,
                        duration=float("nan"), revision=injected, traceparent=injected)
    audit = capsys.readouterr().out
    assert len(audit.splitlines()) == 1
    event = json.loads(audit)
    assert event["action"] == event["outcome"] == "other"
    assert event["actor"] == "anonymous" and event["duration_seconds"] == 0
    assert set(event).isdisjoint({"tool", "backend", "revision"})
    span = export.get_finished_spans()[0]
    assert span.parent is None
    for output in (audit, component.metrics().body.decode(), span.to_json()):
        assert "synthetic" not in output and "Authorization" not in output


def test_prometheus_labels_are_bounded_and_per_replica(recorder, capsys):
    """Vary actor, tool and raw names without creating unbounded time series."""
    component, _ = recorder
    for i in range(50):
        component.event("tool", "ok", tool=f"docs.tool{i}", backend="docs",
                        actor=sha256(str(i).encode()).hexdigest(), revision=i, duration=.25)
        component.event(f"synthetic{i}", f"unknown{i}")
    capsys.readouterr()
    response = component.metrics()
    assert response.headers["content-type"].startswith("text/plain; version=")
    assert response.headers["cache-control"] == "no-store"
    counters = {}
    for family in text_string_to_metric_families(response.body.decode()):
        for sample in family.samples:
            assert set(sample.labels) <= {"action", "outcome", "le"}
            if sample.name == "ag_gateway_events_total":
                counters[sample.labels["action"], sample.labels["outcome"]] = sample.value
    assert counters == {("tool", "ok"): 50, ("other", "other"): 50}
    assert component.registry.get_sample_value("ag_gateway_duration_seconds_sum", {"action": "tool"}) == 12.5
    current = trace.get_tracer_provider()
    replica = EnterpriseTelemetry("production/company", "gateway-1", None)
    try:
        assert trace.get_tracer_provider() is current
        assert b'ag_gateway_events_total{' not in replica.metrics().body
    finally:
        replica.close()


def test_audit_sink_failure_is_counted_without_rethrowing(recorder, monkeypatch):
    """A broken output pipe must not replay side effects or silently hide a lost audit."""
    def unavailable(_text):
        """Simulate a closed log consumer."""
        raise BrokenPipeError

    component, _ = recorder
    monkeypatch.setattr(enterprise_telemetry, "sys", SimpleNamespace(stdout=SimpleNamespace(write=unavailable)))
    component.event("policy", "ok")
    assert component.registry.get_sample_value("ag_gateway_audit_write_failures_total") == 1


@pytest.mark.parametrize("endpoint", ["", "http://collector/v1/traces", "https://user:pass@example.com/v1/traces",
                                      "https://collector/v1/traces?token=synthetic", "https://collector:70000/v1/traces",
                                      "https://collector/", "https://collector/v1/traces#synthetic",
                                      "http://localhost\\@example.invalid/v1/traces"])
def test_collector_requires_safe_explicit_url(endpoint):
    """Reject ambiguous, insecure and credential-bearing collector destinations."""
    with pytest.raises(ValueError, match="OTLP"):
        EnterpriseTelemetry("company", "gateway-0", endpoint)


def test_batch_exporter_is_explicit_and_drained_on_shutdown(monkeypatch):
    """Verify opt-in configuration and shutdown using the real SDK batch processor."""
    sent = []

    def capture(session, request, **kwargs):
        """Retain the serialized OTLP request locally, replacing only network I/O."""
        sent.append((session.max_redirects, session.trust_env, request))
        reply = Response()
        reply.status_code = 200
        reply._content = b""
        return reply

    monkeypatch.setattr(Session, "send", capture)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://unused.example.invalid")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_COMPRESSION", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_COMPRESSION", raising=False)
    disabled = EnterpriseTelemetry("company", "gateway-0", None)
    disabled.event("access", "ok")
    disabled.close()
    assert not sent
    endpoint = "http://127.0.0.1:4318/v1/traces"
    component = EnterpriseTelemetry("company", "gateway-0", endpoint)
    actor = sha256(b"synthetic staff").hexdigest()
    component.event("quota", "limited", actor=actor)
    component.close()
    (redirects, trust_env, request), = sent
    assert redirects == 0 and not trust_env
    assert request.method == "POST" and request.url == endpoint
    assert request.headers["Content-Type"] == "application/x-protobuf"
    assert actor.encode() not in request.body
    resource, = ExportTraceServiceRequest.FromString(request.body).resource_spans
    attributes = {item.key: item.value.string_value for item in resource.resource.attributes}
    assert attributes["service.instance.id"] == "gateway-0"
    span, = resource.scope_spans[0].spans
    assert span.name == "gateway.quota"
