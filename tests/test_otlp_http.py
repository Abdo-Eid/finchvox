"""OpenTelemetry over HTTP, the paths LiveKit uploads to when
LIVEKIT_OBSERVABILITY_URL points at Finchvox."""

import gzip

import duckdb
import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs
from opentelemetry.proto.metrics.v1.metrics_pb2 import (
    Gauge,
    Metric,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
)
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from finchvox.server import UnifiedServer

TRACE_ID = bytes.fromhex("0123456789abcdef0123456789abcdef")
TOKEN = "Bearer eyJhbGciOiJIUzI1NiJ9.do-not-store-me.signature"
PROTOBUF = {"Content-Type": "application/x-protobuf"}


@pytest.fixture
def server(tmp_path):
    unified = UnifiedServer(data_dir=tmp_path)
    with TestClient(unified.app) as client:
        yield client, unified


def replay(client):
    return client.get(f"/api/sessions/{TRACE_ID.hex()}/raw")


def span_request(name="agent_session") -> bytes:
    span = Span(
        trace_id=TRACE_ID,
        span_id=bytes.fromhex("1111111111111111"),
        name=name,
        start_time_unix_nano=1_000_000_000,
        end_time_unix_nano=2_000_000_000,
        attributes=[KeyValue(key="job_id", value=AnyValue(string_value="AJ_1"))],
    )
    request = ExportTraceServiceRequest(
        resource_spans=[ResourceSpans(scope_spans=[ScopeSpans(spans=[span])])]
    )
    return request.SerializeToString()


def log_request(trace_id=TRACE_ID) -> bytes:
    record = LogRecord(
        time_unix_nano=1_500_000_000,
        body=AnyValue(string_value="agent said hi"),
        trace_id=trace_id,
        span_id=bytes.fromhex("1111111111111111"),
    )
    request = ExportLogsServiceRequest(
        resource_logs=[ResourceLogs(scope_logs=[ScopeLogs(log_records=[record])])]
    )
    return request.SerializeToString()


def post(client, path, body, *, gzipped=True, headers=None):
    headers = {**PROTOBUF, **(headers or {})}
    if gzipped:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    return client.post(path, content=body, headers=headers)


class TestTraces:
    def test_gzipped_spans_are_stored_like_grpc_spans(self, server):
        client, _ = server

        response = post(client, "/observability/traces/otlp/v0", span_request())

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/x-protobuf"
        ExportTraceServiceResponse.FromString(response.content)
        [stored] = replay(client).json()["traces"]
        assert stored["name"] == "agent_session"
        assert stored["span_id_hex"] == "1111111111111111"

    def test_uncompressed_spans_are_accepted(self, server):
        client, _ = server

        response = post(client, "/observability/traces/otlp/v0", span_request(), gzipped=False)

        assert response.status_code == 200
        assert replay(client).status_code == 200


class TestLogs:
    def test_logs_are_stored_with_their_trace(self, server):
        client, _ = server

        response = post(client, "/observability/logs/otlp/v0", log_request())
        post(client, "/observability/traces/otlp/v0", span_request())

        assert response.status_code == 200
        ExportLogsServiceResponse.FromString(response.content)
        [record] = replay(client).json()["logs"]
        assert record["body"]["string_value"] == "agent said hi"


class TestMetrics:
    def test_metrics_are_acknowledged_but_not_stored(self, server):
        client, _ = server
        metric = Metric(name="test.gauge", gauge=Gauge(data_points=[NumberDataPoint(as_int=1)]))
        body = ExportMetricsServiceRequest(
            resource_metrics=[ResourceMetrics(scope_metrics=[ScopeMetrics(metrics=[metric])])]
        ).SerializeToString()

        response = post(client, "/observability/metrics/otlp/v0", body)

        assert response.status_code == 200
        result = ExportMetricsServiceResponse.FromString(response.content)
        assert result.partial_success.rejected_data_points == 1
        assert "not stored" in result.partial_success.error_message
        assert client.get("/api/sessions").json()["total_count"] == 0


class TestBadInput:
    def test_a_body_that_is_not_protobuf_is_rejected(self, server):
        client, _ = server

        response = post(client, "/observability/traces/otlp/v0", b"\xff\xfe not protobuf")

        assert response.status_code == 400

    def test_a_broken_gzip_body_is_rejected(self, server):
        client, _ = server

        response = client.post(
            "/observability/traces/otlp/v0",
            content=b"not gzip at all",
            headers={**PROTOBUF, "Content-Encoding": "gzip"},
        )

        assert response.status_code == 400

    def test_an_unknown_compression_is_rejected(self, server):
        client, _ = server

        response = client.post(
            "/observability/traces/otlp/v0",
            content=span_request(),
            headers={**PROTOBUF, "Content-Encoding": "br"},
        )

        assert response.status_code == 415

    def test_a_body_that_unpacks_beyond_the_limit_is_refused(self, server, monkeypatch):
        from finchvox.collector import otlp_http

        monkeypatch.setattr(otlp_http, "MAX_OTLP_BYTES", 1024)
        client, _ = server

        response = post(client, "/observability/traces/otlp/v0", b"\x00" * 10_000)

        assert response.status_code == 413


def test_the_upload_token_is_never_stored(tmp_path):
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        post(client, "/observability/traces/otlp/v0", span_request(), headers={"Authorization": TOKEN})
        post(client, "/observability/logs/otlp/v0", log_request(), headers={"Authorization": TOKEN})
        assert replay(client).status_code == 200
        assert "do-not-store-me" not in replay(client).text
    for path in tmp_path.glob("evidence.duckdb*"):
        assert b"do-not-store-me" not in path.read_bytes()


@pytest.mark.parametrize(
    ("signal", "body"),
    [
        ("traces", span_request()),
        ("logs", log_request()),
    ],
)
def test_database_write_failure_is_retryable(server, monkeypatch, signal, body):
    client, unified = server

    def fail_write(*args):
        raise duckdb.IOException("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(unified.capture, f"_write_{signal}", fail_write)
        assert post(client, f"/observability/{signal}/otlp/v0", body).status_code == 503
    assert post(client, f"/observability/{signal}/otlp/v0", body).content == b""


def test_logs_without_a_trace_are_not_reported_as_stored(server):
    client, _ = server
    response = post(client, "/observability/logs/otlp/v0", log_request(trace_id=b""))
    assert response.status_code == 200
    result = ExportLogsServiceResponse.FromString(response.content)
    assert result.partial_success.rejected_log_records == 1
    assert "trace" in result.partial_success.error_message.lower()
