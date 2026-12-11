"""Convert OpenTelemetry messages to the replay archive representation."""

from google.protobuf.json_format import MessageToDict


class ExportUnavailable(RuntimeError):
    """The collector couldn't commit the batch; the sender may retry it."""


def _record_dict(record, resource, scope) -> dict:
    data = MessageToDict(record, preserving_proto_field_name=True)
    # Protobuf JSON uses base64 for IDs; the archive also keeps the hex form.
    data["trace_id_hex"] = record.trace_id.hex()
    if record.span_id:
        data["span_id_hex"] = record.span_id.hex()
    if resource:
        data["resource"] = MessageToDict(resource, preserving_proto_field_name=True)
    if scope:
        data["instrumentation_scope"] = MessageToDict(scope, preserving_proto_field_name=True)
    return data


def span_record(span, resource_spans, scope_spans) -> dict:
    data = _record_dict(span, resource_spans.resource, scope_spans.scope)
    data.setdefault("span_id_hex", "")
    if span.parent_span_id:
        data["parent_span_id_hex"] = span.parent_span_id.hex()
    return data


def log_record(record, resource_logs, scope_logs) -> dict:
    return _record_dict(record, resource_logs.resource, scope_logs.scope)
