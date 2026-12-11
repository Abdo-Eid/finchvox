import grpc
from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import (
    LogsServiceServicer,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import (
    TraceServiceServicer,
)

from .otlp_records import ExportUnavailable


class TraceCollectorServicer(TraceServiceServicer):
    """Implements the OTLP TraceService gRPC interface."""

    def __init__(self, export_traces):
        self.export_traces = export_traces

    def Export(self, request, context):
        try:
            return self.export_traces(request)
        except ExportUnavailable as error:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(error))


class LogCollectorServicer(LogsServiceServicer):
    """Implements the OTLP LogsService gRPC interface."""

    def __init__(self, export_logs):
        self.export_logs = export_logs

    def Export(self, request, context):
        try:
            return self.export_logs(request)
        except ExportUnavailable as error:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(error))
