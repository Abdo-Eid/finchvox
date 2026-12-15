"""OpenTelemetry over HTTP: the standard ``/ingest/otlp/v1`` routes and the
``/ingest/livekit/observability`` routes LiveKit's SDK uploads to when
LIVEKIT_OBSERVABILITY_URL points at Finchvox."""

import gzip
from contextlib import contextmanager
from urllib.parse import urlsplit

import duckdb
import pytest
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

from finchvox.call_catalog import deployment_storage_id
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for, livekit_url, upload_token

TRACE_ID = bytes.fromhex("0123456789abcdef0123456789abcdef")
# What the LiveKit SDK sends in Authorization: a LiveKit JWT Finchvox cannot verify.
SDK_JWT = "Bearer eyJhbGciOiJIUzI1NiJ9.do-not-store-me.signature"
PROTOBUF = {"Content-Type": "application/x-protobuf"}
SIGNALS = ("traces", "logs", "metrics")
STORED_ID = deployment_storage_id("upload:test-worker", TRACE_ID.hex())

ROUTES = {
    "standard": lambda signal: f"/ingest/otlp/v1/{signal}",
    "livekit": lambda signal: f"/ingest/livekit/observability/{signal}/otlp/v0",
}


@pytest.fixture(params=sorted(ROUTES))
def route(request):
    """Both route families take the same bearer credential and the same bodies."""
    return ROUTES[request.param]


@pytest.fixture
def server(tmp_path):
    unified = UnifiedServer(data_dir=tmp_path)
    with client_for(unified) as client:
        yield client, unified


@contextmanager
def extra_client(unified, **kwargs):
    """A signed-in client with no default credential, on a server already running.

    It is not entered as a TestClient, because the fixture's client owns the
    server's lifespan and it must start only once.
    """
    yield client_for(unified, credential=None, **kwargs)


def sdk_route(unified, signal, token=None):
    """What the SDK requests: the credential in the path, ahead of its own paths."""
    base = urlsplit(livekit_url(unified)).path if token is None else f"/ingest/livekit/{token}"
    return f"{base}/observability/{signal}/otlp/v0"


def replay(client):
    return client.get(f"/api/sessions/{STORED_ID}/raw")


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


def metric_request() -> bytes:
    metric = Metric(name="test.gauge", gauge=Gauge(data_points=[NumberDataPoint(as_int=1)]))
    return ExportMetricsServiceRequest(
        resource_metrics=[ResourceMetrics(scope_metrics=[ScopeMetrics(metrics=[metric])])]
    ).SerializeToString()


BODIES = {"traces": span_request, "logs": log_request, "metrics": metric_request}


def post(client, path, body, *, gzipped=True, headers=None):
    headers = {**PROTOBUF, **(headers or {})}
    if gzipped:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    return client.post(path, content=body, headers=headers)


class TestTraces:
    def test_gzipped_spans_are_stored(self, server, route):
        client, _ = server

        response = post(client, route("traces"), span_request())

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/x-protobuf"
        ExportTraceServiceResponse.FromString(response.content)
        [stored] = replay(client).json()["traces"]
        assert stored["name"] == "agent_session"
        assert stored["span_id_hex"] == "1111111111111111"

    def test_uncompressed_spans_are_accepted(self, server, route):
        client, _ = server

        response = post(client, route("traces"), span_request(), gzipped=False)

        assert response.status_code == 200
        assert replay(client).status_code == 200


class TestLogs:
    def test_logs_are_stored_with_their_trace(self, server, route):
        client, _ = server

        response = post(client, route("logs"), log_request())
        post(client, route("traces"), span_request())

        assert response.status_code == 200
        ExportLogsServiceResponse.FromString(response.content)
        [record] = replay(client).json()["logs"]
        assert record["body"]["string_value"] == "agent said hi"


class TestMetrics:
    def test_metrics_are_acknowledged_but_not_stored(self, server, route):
        client, _ = server

        response = post(client, route("metrics"), metric_request())

        assert response.status_code == 200
        result = ExportMetricsServiceResponse.FromString(response.content)
        assert result.partial_success.rejected_data_points == 1
        assert "not stored" in result.partial_success.error_message
        assert client.get("/api/sessions").json()["total_count"] == 0


class TestBadInput:
    def test_a_body_that_is_not_protobuf_is_rejected(self, server, route):
        client, _ = server

        response = post(client, route("traces"), b"\xff\xfe not protobuf")

        assert response.status_code == 400

    def test_a_broken_gzip_body_is_rejected(self, server, route):
        client, _ = server

        response = client.post(
            route("traces"),
            content=b"not gzip at all",
            headers={**PROTOBUF, "Content-Encoding": "gzip"},
        )

        assert response.status_code == 400

    def test_an_unknown_compression_is_rejected(self, server, route):
        client, _ = server

        response = client.post(
            route("traces"),
            content=span_request(),
            headers={**PROTOBUF, "Content-Encoding": "br"},
        )

        assert response.status_code == 415

    def test_a_body_that_unpacks_beyond_the_limit_is_refused(self, server, route, monkeypatch):
        from finchvox.collector import otlp_http

        monkeypatch.setattr(otlp_http, "MAX_OTLP_BYTES", 1024)
        client, _ = server

        response = post(client, route("traces"), b"\x00" * 10_000)

        assert response.status_code == 413


class TestCredential:
    """Access is decided before any body is read, on both route families."""

    @pytest.mark.parametrize("signal", SIGNALS)
    def test_the_sdk_path_credential_is_accepted_for_every_signal(self, server, signal):
        _, unified = server
        with extra_client(unified) as client:
            response = post(
                client, sdk_route(unified, signal), BODIES[signal](),
                headers={"Authorization": SDK_JWT},
            )

        assert response.status_code == 200

    def test_a_path_credential_stores_the_call_under_its_deployment(self, server):
        client, unified = server
        with extra_client(unified, name="other-worker") as other:
            post(other, sdk_route(unified, "traces", upload_token(unified, "other-worker")), span_request())

        assert replay(client).status_code == 404
        other_id = deployment_storage_id("upload:other-worker", TRACE_ID.hex())
        assert client.get(f"/api/sessions/{other_id}/raw").status_code == 200

    @pytest.mark.parametrize("signal", SIGNALS)
    @pytest.mark.parametrize("token", ["not-a-credential", ""])
    def test_a_wrong_or_missing_path_token_is_refused_before_the_body_is_read(
        self, server, signal, token
    ):
        _, unified = server
        # The body is not even valid gzip, so reading it would be a 400.
        with extra_client(unified) as client:
            response = client.post(
                sdk_route(unified, signal, token), content=b"\xff not gzip",
                headers={**PROTOBUF, "Content-Encoding": "gzip", "Authorization": SDK_JWT},
            )

        assert response.status_code == 401
        assert "Upload credential required" in response.json()["detail"]

    def test_a_wrong_path_token_is_not_rescued_by_a_valid_bearer_header(self, server):
        client, unified = server

        response = post(client, sdk_route(unified, "traces", "not-a-credential"), span_request())

        assert response.status_code == 401

    @pytest.mark.parametrize("signal", SIGNALS)
    def test_the_sdks_own_livekit_header_is_not_a_finchvox_credential(self, server, signal):
        _, unified = server
        with extra_client(unified) as client:
            response = client.post(
                f"/ingest/livekit/observability/{signal}/otlp/v0", content=b"\xff not gzip",
                headers={**PROTOBUF, "Content-Encoding": "gzip", "Authorization": SDK_JWT},
            )

        assert response.status_code == 401
        assert replay(client).status_code == 404

    @pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer not-a-credential"}])
    def test_standard_routes_need_a_valid_bearer_credential(self, server, route, header):
        _, unified = server
        with extra_client(unified) as client:
            response = client.post(
                route("traces"), content=b"\xff not gzip",
                headers={**PROTOBUF, "Content-Encoding": "gzip", **header},
            )

        assert response.status_code == 401

    def test_a_bearer_header_also_works_on_the_rewritten_sdk_path(self, server):
        client, _ = server

        response = post(client, route_for("livekit", "traces"), span_request())

        assert response.status_code == 200

    @pytest.mark.parametrize(
        "path",
        [
            "/observability/traces/otlp/v0",
            "/observability/logs/otlp/v0",
            "/observability/metrics/otlp/v0",
            "/observability/recordings/v0",
            "/collector/livekit/report",
            "/collector/audio",
        ],
    )
    def test_the_old_bare_upload_routes_are_gone(self, server, path):
        client, _ = server

        assert post(client, path, span_request()).status_code == 404


def route_for(family, signal):
    return ROUTES[family](signal)


@pytest.mark.parametrize("family", sorted(ROUTES))
def test_neither_the_bearer_token_nor_the_sdks_jwt_is_stored(tmp_path, family):
    unified = UnifiedServer(data_dir=tmp_path)
    token = upload_token(unified)
    with client_for(unified, credential=None) as client:
        bearer ={"Authorization": f"Bearer {token}"}
        post(client, route_for(family, "traces"), span_request(), headers=bearer)
        post(client, route_for(family, "logs"), log_request(), headers=bearer)
        # The SDK's own request: its JWT in the header, the credential in the path.
        post(client, sdk_route(unified, "traces"), span_request("agent_turn"), headers={"Authorization": SDK_JWT})
        post(client, sdk_route(unified, "logs"), log_request(), headers={"Authorization": SDK_JWT})
        assert replay(client).status_code == 200
        for secret in (token, "do-not-store-me"):
            assert secret not in replay(client).text
    for path in tmp_path.glob("evidence.duckdb*"):
        for secret in (token, "do-not-store-me"):
            assert secret.encode() not in path.read_bytes()


@pytest.mark.parametrize(
    ("signal", "body"),
    [
        ("traces", span_request()),
        ("logs", log_request()),
    ],
)
def test_database_write_failure_is_retryable(server, route, monkeypatch, signal, body):
    client, unified = server

    def fail_write(*args):
        raise duckdb.IOException("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(unified.capture, f"_write_{signal}", fail_write)
        assert post(client, route(signal), body).status_code == 503
    assert post(client, route(signal), body).content == b""


def test_logs_without_a_trace_are_not_reported_as_stored(server, route):
    client, _ = server
    response = post(client, route("logs"), log_request(trace_id=b""))
    assert response.status_code == 200
    result = ExportLogsServiceResponse.FromString(response.content)
    assert result.partial_success.rejected_log_records == 1
    assert "trace" in result.partial_success.error_message.lower()
