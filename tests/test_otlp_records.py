from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from finchvox.collector.otlp_records import span_record


def test_span_fields_round_trip_to_replay_representation():
    span = Span(
        trace_id=bytes.fromhex("0102030405060708090a0b0c0d0e0f10"),
        span_id=b"\xee" * 8,
        parent_span_id=b"\xdd" * 8,
        name="synthetic-span",
        start_time_unix_nano=1640000000000000001,
        end_time_unix_nano=1640000001000000002,
        attributes=[KeyValue(key="http.method", value=AnyValue(string_value="GET"))],
    )
    resource = ResourceSpans()
    resource.resource.attributes.add(key="service.name", value=AnyValue(string_value="test"))
    scope = ScopeSpans()
    scope.scope.name = "test-instrumentation"

    saved = span_record(span, resource, scope)
    assert saved["trace_id_hex"] == "0102030405060708090a0b0c0d0e0f10"
    assert saved["span_id_hex"] == "ee" * 8
    assert saved["parent_span_id_hex"] == "dd" * 8
    assert saved["start_time_unix_nano"] == "1640000000000000001"
    assert saved["end_time_unix_nano"] == "1640000001000000002"
    assert saved["attributes"][0]["value"] == {"string_value": "GET"}
    assert saved["resource"]["attributes"][0]["value"] == {"string_value": "test"}
    assert saved["instrumentation_scope"]["name"] == "test-instrumentation"
