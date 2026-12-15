"""OpenTelemetry over HTTP with protobuf bodies (OTLP/HTTP).

LiveKit Agents uploads its observability data this way when
``LIVEKIT_OBSERVABILITY_URL`` points at Finchvox. Spans and logs are stored exactly
through the same writers as every other upload; metrics are not stored.
"""

import zlib
from collections.abc import Callable

from google.protobuf.message import DecodeError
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

from .config import MAX_OTLP_BYTES

PROTOBUF_MEDIA_TYPE = "application/x-protobuf"


class OtlpBodyError(ValueError):
    """The body is not valid gzip or not the expected protobuf message."""


class OtlpBodyTooLarge(ValueError):
    """The body unpacks to more than ``MAX_OTLP_BYTES``."""


class UnsupportedEncoding(ValueError):
    """The body uses a ``Content-Encoding`` other than gzip or none."""


def unpack_body(body: bytes, content_encoding: str | None) -> bytes:
    """Return the protobuf bytes, unzipping gzip without exceeding the size limit."""
    encoding = (content_encoding or "identity").strip().lower()
    if encoding == "identity":
        data = body
    elif encoding == "gzip":
        data = _gunzip(body)
    else:
        raise UnsupportedEncoding(f"Unsupported Content-Encoding: {encoding}")
    if len(data) > MAX_OTLP_BYTES:
        raise OtlpBodyTooLarge(f"Body is larger than {MAX_OTLP_BYTES} bytes")
    return data


def _gunzip(body: bytes) -> bytes:
    # Stop one byte past the limit, so a small body that unpacks to gigabytes
    # never reaches memory.
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        data = decompressor.decompress(body, MAX_OTLP_BYTES + 1)
    except zlib.error as e:
        raise OtlpBodyError("Body is not valid gzip") from e
    if len(data) > MAX_OTLP_BYTES or decompressor.unconsumed_tail:
        raise OtlpBodyTooLarge(f"Body unpacks to more than {MAX_OTLP_BYTES} bytes")
    if not decompressor.eof:
        raise OtlpBodyError("gzip body is incomplete")
    return data


def _parse(message_type, data: bytes):
    try:
        return message_type.FromString(data)
    except DecodeError as e:
        raise OtlpBodyError(f"Body is not a valid {message_type.__name__}") from e


class OtlpHttpReceiver:
    """Decodes OTLP/HTTP exports and hands them to the capture writers."""

    def __init__(
        self,
        export_traces: Callable[[ExportTraceServiceRequest, str], ExportTraceServiceResponse],
        export_logs: Callable[[ExportLogsServiceRequest, str], ExportLogsServiceResponse],
    ):
        self.export_traces = export_traces
        self.export_logs = export_logs

    def receive_traces(self, body: bytes, content_encoding: str | None, deployment: str) -> bytes:
        request = _parse(ExportTraceServiceRequest, unpack_body(body, content_encoding))
        return self.export_traces(request, deployment).SerializeToString()

    def receive_logs(self, body: bytes, content_encoding: str | None, deployment: str) -> bytes:
        request = _parse(ExportLogsServiceRequest, unpack_body(body, content_encoding))
        return self.export_logs(request, deployment).SerializeToString()

    def receive_metrics(self, body: bytes, content_encoding: str | None, deployment: str) -> bytes:
        request = _parse(ExportMetricsServiceRequest, unpack_body(body, content_encoding))
        rejected = sum(
            len(getattr(metric, data).data_points)
            for resource in request.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if (data := metric.WhichOneof("data")) is not None
        )
        response = ExportMetricsServiceResponse()
        if rejected:
            response.partial_success.rejected_data_points = rejected
            response.partial_success.error_message = "Raw OTLP metrics are not stored by Finchvox."
        return response.SerializeToString()
