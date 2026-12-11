"""Error paths must retain a traceback without exposing details to the agent."""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from google.protobuf.json_format import SerializeToJsonError
from loguru import logger
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord
from opentelemetry.proto.trace.v1.trace_pb2 import Span

from finchvox import environment as environment_module
from finchvox.collector import otlp_records
from finchvox.collector.audio_handler import AudioHandler
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.environment import EnvironmentSpanProcessor

ERROR_TEXT = "cannot open {path}"


@pytest.fixture
def error_records():
    records = []
    sink_id = logger.add(lambda message: records.append(message.record), level="ERROR")
    yield records
    logger.remove(sink_id)


@pytest.fixture
def capture(tmp_path):
    store = DuckDBCapture(tmp_path)
    try:
        yield store
    finally:
        store.close()


def _assert_traceback_logged(records):
    assert records
    assert records[-1]["exception"] is not None
    assert ERROR_TEXT in str(records[-1]["exception"].value)


def test_unconvertible_log_does_not_drop_the_rest_of_its_batch(capture, monkeypatch, error_records):
    original = otlp_records.MessageToDict

    def convert(record, **kwargs):
        if isinstance(record, LogRecord) and record.time_unix_nano == 1:
            raise SerializeToJsonError(ERROR_TEXT)
        return original(record, **kwargs)

    monkeypatch.setattr(otlp_records, "MessageToDict", convert)
    request = ExportLogsServiceRequest()
    records = request.resource_logs.add().scope_logs.add().log_records
    for timestamp in (1, 2):
        records.add(trace_id=b"\xab" * 16, time_unix_nano=timestamp)
    assert capture.export_logs(request).partial_success.rejected_log_records == 1
    with capture.read() as db:
        assert db.execute("SELECT count(*) FROM raw_logs").fetchone() == (1,)
    _assert_traceback_logged(error_records)


def test_unconvertible_span_logs_traceback(capture, monkeypatch, error_records):
    original = otlp_records.MessageToDict

    def convert(record, **kwargs):
        if isinstance(record, Span) and record.name == "bad":
            raise SerializeToJsonError(ERROR_TEXT)
        return original(record, **kwargs)

    monkeypatch.setattr(otlp_records, "MessageToDict", convert)
    request = ExportTraceServiceRequest()
    spans = request.resource_spans.add().scope_spans.add().spans
    spans.add(trace_id=b"\xab" * 16, span_id=b"\x01" * 8, name="bad")
    spans.add(trace_id=b"\xab" * 16, span_id=b"\x02" * 8, name="agent_session")
    response = capture.export_traces(request)
    assert response.partial_success.rejected_spans == 1
    assert ERROR_TEXT not in response.partial_success.error_message
    with capture.read() as db:
        assert db.execute("SELECT count(*) FROM raw_spans").fetchone() == (1,)
    _assert_traceback_logged(error_records)


def test_environment_upload_error_never_reaches_the_users_agent(monkeypatch):
    async def unexpected_failure(self, trace_id, env):
        raise KeyError("something nobody predicted")

    monkeypatch.setattr(EnvironmentSpanProcessor, "_send_environment", unexpected_failure)
    monkeypatch.setattr(environment_module, "get_captured_environment", lambda: {"os": "test"})
    span = Mock()
    span.get_span_context.return_value.trace_id = 0x1234
    EnvironmentSpanProcessor("http://localhost:3000").on_end(span)


@pytest.mark.parametrize("error_type", [OSError, ValueError])
def test_audio_handler_logs_traceback_on_write_error(tmp_path, monkeypatch, error_records, error_type):
    def failing_mkdir(self, *args, **kwargs):
        raise error_type(ERROR_TEXT)

    monkeypatch.setattr(Path, "mkdir", failing_mkdir)
    result = asyncio.run(AudioHandler(tmp_path).save_audio_chunk("a" * 32, 0, b"audio", {}))
    assert result is None
    _assert_traceback_logged(error_records)


def test_audio_handler_returns_none_for_unserializable_metadata(tmp_path, error_records):
    result = asyncio.run(
        AudioHandler(tmp_path).save_audio_chunk("a" * 32, 0, b"audio", {"bad": object()})
    )
    assert result is None
    assert error_records
    assert error_records[-1]["exception"] is not None
