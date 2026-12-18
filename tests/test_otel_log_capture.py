import logging

import pytest
from opentelemetry import trace
from opentelemetry.context import get_current
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

import finchvox.livekit as livekit_helpers
from finchvox.client import Connection

CONNECTION = Connection("http://finchvox:3000", "fvox_upload_test_token")


def otel_handlers(root):
    return [
        handler
        for handler in root.handlers
        if isinstance(handler, LoggingHandler) or type(handler).__name__ == "TraceContextLoggingHandler"
    ]


@pytest.fixture
def isolated_log_capture(monkeypatch):
    from opentelemetry.exporter.otlp.proto.http import _log_exporter

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(livekit_helpers, "_logger_provider", None)
    monkeypatch.setattr(root, "level", logging.DEBUG)
    exporter = InMemoryLogRecordExporter()
    exporter_kwargs = []

    def make_exporter(**kwargs):
        exporter_kwargs.append(kwargs)
        return exporter

    monkeypatch.setattr(_log_exporter, "OTLPLogExporter", make_exporter)
    exporter.kwargs = exporter_kwargs
    instrumentor = LoggingInstrumentor()
    already_instrumented = instrumentor.is_instrumented_by_opentelemetry

    yield root, exporter

    if not already_instrumented and instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    for handler in otel_handlers(root):
        otel_handler = getattr(handler, "_otel_handler", handler)
        otel_handler._logger_provider.shutdown()
        handler.close()


def pipecat_setup(monkeypatch):
    pytest.importorskip("pipecat")
    import finchvox.pipecat as pipecat_helpers

    monkeypatch.setattr(pipecat_helpers, "_setup_loguru_bridge", lambda: None)
    monkeypatch.setattr(pipecat_helpers, "_get_pipecat_context", get_current)
    return pipecat_helpers


@pytest.mark.parametrize("platform", ["livekit", "pipecat"])
def test_explicit_log_handler_preserves_context_and_source(isolated_log_capture, monkeypatch, platform):
    root, exporter = isolated_log_capture
    if platform == "livekit":
        provider = livekit_helpers._setup_log_export("agent", CONNECTION)
    else:
        pipecat_helpers = pipecat_setup(monkeypatch)
        pipecat_helpers._setup_log_capture("agent", CONNECTION)
        provider = otel_handlers(root)[0]._otel_handler._logger_provider
        assert len(otel_handlers(root)) == 1  # No automatic second OTel handler.

    handler = otel_handlers(root)[0]
    handler = getattr(handler, "_otel_handler", handler)
    assert isinstance(handler, LoggingHandler)
    context = SpanContext(
        trace_id=123,
        span_id=456,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    record = logging.LogRecord(
        "finchvox.tests", logging.INFO, "agent.py", 42, "hello", (), None,
        func="entrypoint",
    )
    with trace.use_span(NonRecordingSpan(context), end_on_exit=False):
        root.handle(record)
    assert provider.force_flush()

    records = [item.log_record for item in exporter.get_finished_logs()]
    message = next(item for item in records if item.body == "hello")
    assert message.trace_id == 123
    assert message.span_id == 456
    assert message.attributes["code.file.path"] == "agent.py"
    assert message.attributes["code.function.name"] == "entrypoint"
    assert message.attributes["code.line.number"] == 42


def test_logs_are_exported_over_http_with_the_upload_credential(isolated_log_capture):
    _, exporter = isolated_log_capture

    livekit_helpers._setup_log_export("agent", CONNECTION)

    assert exporter.kwargs == [
        {
            "endpoint": "http://finchvox:3000/ingest/otlp/v1/logs",
            "headers": {"Authorization": "Bearer fvox_upload_test_token"},
            "timeout": livekit_helpers._OTLP_TIMEOUT_SECONDS,
        }
    ]


def test_livekit_log_setup_does_not_add_duplicate_handlers(isolated_log_capture):
    root, _ = isolated_log_capture
    first = livekit_helpers._setup_log_export("agent", CONNECTION)
    second = livekit_helpers._setup_log_export("agent", CONNECTION)

    assert second is first
    assert len(otel_handlers(root)) == 1


def test_livekit_does_not_export_otlp_failures_to_the_same_finchvox(isolated_log_capture):
    _, exporter = isolated_log_capture
    provider = livekit_helpers._setup_log_export("agent", CONNECTION)

    logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter").error("Export failed")
    logging.getLogger("livekit.agents").warning("Application message")
    assert provider.force_flush()

    assert [item.log_record.body for item in exporter.get_finished_logs()] == [
        "Application message"
    ]
