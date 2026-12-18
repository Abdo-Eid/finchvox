import logging
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest
from loguru import logger
from opentelemetry import trace
from opentelemetry.context import get_current
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

import finchvox.livekit as livekit_helpers
from finchvox.client import DEFAULT_URL, Connection

TOKEN = "fvox_upload_test_token"


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    monkeypatch.delenv("FINCHVOX_URL", raising=False)
    monkeypatch.delenv("FINCHVOX_UPLOAD_TOKEN", raising=False)
    monkeypatch.delenv("LIVEKIT_OBSERVABILITY_URL", raising=False)
    monkeypatch.setattr(livekit_helpers, "_tracer_provider", None)
    monkeypatch.setattr(livekit_helpers, "_connection", None)


@pytest.fixture
def livekit_setup(monkeypatch):
    from opentelemetry.exporter.otlp.proto.http import trace_exporter
    from opentelemetry.sdk import trace as sdk_trace
    from opentelemetry.sdk.trace import export

    telemetry = ModuleType("livekit.agents.telemetry")
    telemetry.set_tracer_provider = Mock()
    monkeypatch.setitem(sys.modules, "livekit.agents.telemetry", telemetry)
    provider = Mock()
    exporter_class = Mock()
    monkeypatch.setattr(sdk_trace, "TracerProvider", Mock(return_value=provider))
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", exporter_class)
    monkeypatch.setattr(export, "BatchSpanProcessor", Mock())
    monkeypatch.setattr(Connection, "check_in_background", Mock())
    monkeypatch.setenv("FINCHVOX_UPLOAD_TOKEN", TOKEN)
    return telemetry, provider, exporter_class


@pytest.mark.parametrize("allow_pii", [False, True, None])
def test_init_passes_the_privacy_policy_to_livekit(livekit_setup, allow_pii):
    """Left unset, LiveKit applies LIVEKIT_TELEMETRY_ALLOW_PII, as on the no-code path."""
    telemetry, provider, _ = livekit_setup
    policy = {} if allow_pii is None else {"allow_pii": allow_pii}
    result = livekit_helpers.init(capture_logs=False, metadata={"environment": "test"}, **policy)

    assert result is provider
    telemetry.set_tracer_provider.assert_called_once_with(
        provider, metadata={"environment": "test"}, allow_pii=allow_pii
    )


def test_init_keeps_the_release_from_the_build_stamp(livekit_setup, monkeypatch):
    """Finchvox compares releases by service.version, which the build stamps in OTEL_RESOURCE_ATTRIBUTES."""
    from opentelemetry.sdk import trace as sdk_trace

    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.version=r42,service.name=ignored")

    livekit_helpers.init("kebab-voice", capture_logs=False)

    attributes = sdk_trace.TracerProvider.call_args.kwargs["resource"].attributes
    assert (attributes["service.name"], attributes["service.version"]) == ("kebab-voice", "r42")


def test_spans_carry_the_job_id_without_livekit_cloud(monkeypatch):
    """LiveKit stamps the job only for Cloud; the 1.9 shutdown trace needs it to join its call."""
    import livekit.agents
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(livekit_helpers._JobSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    job = Mock()
    job.job.id, job.job.room.sid = "AJ_synthetic", "RM_synthetic"
    tracer = provider.get_tracer("test")

    tracer.start_span("outside_a_job").end()
    monkeypatch.setattr(livekit.agents, "get_job_context", lambda required=True: job)
    tracer.start_span("job_shutdown").end()

    outside, shutdown = exporter.get_finished_spans()
    assert "job_id" not in outside.attributes
    assert (shutdown.attributes["job_id"], shutdown.attributes["room_id"]) == ("AJ_synthetic", "RM_synthetic")


def test_init_warns_when_the_no_code_hookup_is_also_set(livekit_setup, monkeypatch, caplog):
    monkeypatch.setenv("LIVEKIT_OBSERVABILITY_URL", "http://localhost:3000")

    with caplog.at_level(logging.WARNING, logger="finchvox.livekit"):
        livekit_helpers.init(capture_logs=False)

    assert any("LIVEKIT_OBSERVABILITY_URL" in message for message in caplog.messages)


def test_init_does_not_warn_without_it(livekit_setup, caplog):
    with caplog.at_level(logging.WARNING, logger="finchvox.livekit"):
        livekit_helpers.init(capture_logs=False)

    assert not any("LIVEKIT_OBSERVABILITY_URL" in message for message in caplog.messages)


def test_init_never_retries_without_privacy_policy(livekit_setup):
    telemetry, _, _ = livekit_setup
    telemetry.set_tracer_provider.side_effect = TypeError("unsupported allow_pii")

    with pytest.raises(TypeError, match="unsupported allow_pii"):
        livekit_helpers.init(capture_logs=False, allow_pii=False)

    assert telemetry.set_tracer_provider.call_count == 1


def test_init_exports_spans_over_http_with_the_upload_credential(livekit_setup):
    _, _, exporter_class = livekit_setup

    livekit_helpers.init(capture_logs=False, url="http://finchvox:3000/", token="fvox_explicit")

    exporter_class.assert_called_once_with(
        endpoint="http://finchvox:3000/ingest/otlp/v1/traces",
        headers={"Authorization": "Bearer fvox_explicit"},
        timeout=livekit_helpers._OTLP_TIMEOUT_SECONDS,
    )


def test_init_reports_the_environment_for_the_environment_tab(livekit_setup, monkeypatch):
    from finchvox.environment import EnvironmentSpanProcessor

    captured = Mock()
    monkeypatch.setattr(livekit_helpers, "capture_environment", captured)
    _, provider, _ = livekit_setup

    livekit_helpers.init(capture_logs=False, url="http://finchvox:3000")

    captured.assert_called_once_with()
    processors = [
        call.args[0]
        for call in provider.add_span_processor.call_args_list
        if isinstance(call.args[0], EnvironmentSpanProcessor)
    ]
    assert len(processors) == 1
    assert processors[0]._connection == Connection("http://finchvox:3000", TOKEN)


def test_init_checks_the_credential_in_the_background(livekit_setup):
    livekit_helpers.init(capture_logs=False, url="http://finchvox:3000")

    Connection.check_in_background.assert_called_once_with()


class TestConnectionResolve:
    def test_defaults_to_the_local_server(self, monkeypatch):
        monkeypatch.setenv("FINCHVOX_UPLOAD_TOKEN", TOKEN)

        assert Connection.resolve() == Connection(DEFAULT_URL, TOKEN)
        assert DEFAULT_URL == "http://127.0.0.1:3000"

    def test_environment_replaces_the_defaults(self, monkeypatch):
        monkeypatch.setenv("FINCHVOX_URL", "https://finchvox.example/")
        monkeypatch.setenv("FINCHVOX_UPLOAD_TOKEN", "fvox_from_env")

        assert Connection.resolve() == Connection("https://finchvox.example", "fvox_from_env")

    def test_arguments_beat_the_environment(self, monkeypatch):
        monkeypatch.setenv("FINCHVOX_URL", "https://finchvox.example")
        monkeypatch.setenv("FINCHVOX_UPLOAD_TOKEN", "fvox_from_env")

        resolved = Connection.resolve("http://other:3000/", "fvox_explicit")

        assert resolved == Connection("http://other:3000", "fvox_explicit")

    def test_each_setting_resolves_independently(self, monkeypatch):
        monkeypatch.setenv("FINCHVOX_URL", "https://finchvox.example")

        assert Connection.resolve(token="fvox_explicit") == Connection(
            "https://finchvox.example", "fvox_explicit"
        )

    def test_a_missing_token_warns_and_sends_no_credential(self):
        messages = []
        sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
        try:
            resolved = Connection.resolve()
        finally:
            logger.remove(sink_id)

        assert resolved.token is None
        assert resolved.headers == {}
        assert any("FINCHVOX_UPLOAD_TOKEN" in message for message in messages)

    def test_a_token_does_not_warn(self):
        messages = []
        sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
        try:
            Connection.resolve(token=TOKEN)
        finally:
            logger.remove(sink_id)

        assert messages == []

    def test_builds_the_call_urls_and_bearer_header(self):
        connection = Connection("http://finchvox:3000", TOKEN)

        assert connection.headers == {"Authorization": f"Bearer {TOKEN}"}
        assert (
            connection.call_url("a" * 32, "recording/complete")
            == f"http://finchvox:3000/ingest/v1/calls/{'a' * 32}/recording/complete"
        )


def test_pipecat_log_context_prefers_active_native_span():
    pytest.importorskip("pipecat")
    import finchvox.pipecat

    context = SpanContext(123, 456, False, TraceFlags(TraceFlags.SAMPLED))
    with trace.use_span(NonRecordingSpan(context), end_on_exit=False):
        assert finchvox.pipecat._get_pipecat_context() is get_current()
