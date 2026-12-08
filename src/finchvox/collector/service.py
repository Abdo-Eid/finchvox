from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import (
    LogsServiceServicer,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import (
    TraceServiceServicer,
)

from .otlp_requests import write_logs_request, write_trace_request
from .writer import LogWriter, SpanWriter


class TraceCollectorServicer(TraceServiceServicer):
    """Implements the OTLP TraceService gRPC interface."""

    def __init__(self, span_writer: SpanWriter):
        self.span_writer = span_writer

    def Export(self, request, context):
        return write_trace_request(request, self.span_writer)


class LogCollectorServicer(LogsServiceServicer):
    """Implements the OTLP LogsService gRPC interface."""

    def __init__(self, log_writer: LogWriter):
        self.log_writer = log_writer

    def Export(self, request, context):
        return write_logs_request(request, self.log_writer)
