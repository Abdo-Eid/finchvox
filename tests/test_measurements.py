"""Agent measurements: span events the agent adds for facts Finchvox can't see."""

import logging
import math

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from finchvox import labels as label_rules
from finchvox import measurements
from finchvox.livekit import record_measurement
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for
from tests.test_analysis_records import (
    PREFIX,
    analysis_client,
    ready_catalog,
    span,
    upload_trace,
)
from tests.test_analysis_records import WINDOW as ZIP_WINDOW
from tests.test_duckdb_livekit import START, send
from tests.test_duckdb_livekit import WINDOW as OTLP_WINDOW

SECOND = 1_000_000_000
BOOKING = {measurements.NAME: "booking_confirmed", measurements.VALUE: 1}


@pytest.mark.parametrize(("attributes", "reason"), [
    (BOOKING, None),
    ({**BOOKING, measurements.VALUE: 2.5, measurements.UNIT: "EGP", measurements.ID: 301}, None),
    ({**BOOKING, measurements.NAME: "Booking"}, "name"),
    ({**BOOKING, measurements.NAME: "finchvox.booking"}, "reserved"),
    ({**BOOKING, measurements.NAME: "lk.booking"}, "reserved"),
    ({**BOOKING, measurements.VALUE: True}, "finite number"),
    ({**BOOKING, measurements.VALUE: "1"}, "finite number"),
    ({**BOOKING, measurements.VALUE: math.nan}, "finite number"),
    ({**BOOKING, measurements.VALUE: math.inf}, "finite number"),
    ({**BOOKING, measurements.UNIT: "x" * 33}, "unit"),
    ({**BOOKING, measurements.ID: "x" * 129}, "id"),
    ({**BOOKING, measurements.ID: True}, "id"),
])
def test_the_event_rules(attributes, reason):
    problem = measurements.problem(attributes)
    assert (problem is None) == (reason is None)
    assert reason is None or reason in problem


def test_labels_keep_what_the_agent_sends_within_the_shape_rules():
    labels = {
        "branch": "nasr-city", "attempt": 2, "retried": True,
        "prompt_version": "20261216",  # A date-style version is kept: values aren't inspected.
        "Bad": "x",  # Not a valid key.
        "note": "x" * 65,  # Longer than a label value may be.
    }
    measurement = measurements.parse(measurements.event_attributes("booking_confirmed", 1, labels=labels))
    assert measurement.labels == {
        "attempt": "2", "branch": "nasr-city", "prompt_version": "20261216", "retried": "true",
    }
    assert measurement.dropped_labels == ["Bad", "note"]
    many = measurements.parse(measurements.event_attributes(
        "booking_confirmed", 1, labels={f"label_{index}": "a" for index in range(10)},
    ))
    assert len(many.labels) == label_rules.MAX_LABELS and many.dropped_labels == ["label_8", "label_9"]


def event(*attributes, time=0):
    return {"time_unix_nano": str(time), "name": "finchvox.measurement",
            "attributes": [{"key": key, "value": value} for key, value in attributes]}


def booking(*extra):
    return (("finchvox.measurement.name", {"string_value": "booking_confirmed"}), *extra)


def test_events_become_rows_and_broken_ones_are_counted(tmp_path):
    tool = span("function_tool", "tool", 1, "root", [("lk.function_tool.name", {"string_value": "place_order"})])
    tool["events"] = [
        {"name": "exception", "attributes": []},  # Not a measurement: left alone.
        # OTLP JSON carries integers as text, so int_value "1" is the number 1.
        event(*booking(("finchvox.measurement.value", {"int_value": "1"}),
                       ("finchvox.measurement.id", {"string_value": "O301"}),
                       ("finchvox.label.branch", {"string_value": "nasr-city"}),
                       ("finchvox.label.Branch", {"string_value": "x"}),  # A bad key: dropped.
                       ("finchvox.label.note", {"string_value": "x" * 65})), time=5),  # Too long: dropped.
        # The same text in string_value is text, not a number.
        event(*booking(("finchvox.measurement.value", {"string_value": "1"}))),
        event(*booking(("finchvox.measurement.value", {"double_value": "NaN"}))),
        event(*booking(("finchvox.measurement.value", {"bool_value": True}))),
        event(("finchvox.measurement.name", {"string_value": "lk.reserved"}),
              ("finchvox.measurement.value", {"double_value": 1.0})),
    ]
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "events", span("agent_session", "root", service="voice"), tool).is_success
        status = ready_catalog(client)["index"]
        assert (status["measurements_skipped"], status["labels_dropped"]) == (4, 2)
        response = client.post(f"{PREFIX}/query", json={"dataset": "measurements", **ZIP_WINDOW})
        assert response.status_code == 200, response.text
        [row] = response.json()["rows"]
    assert {key: row[key] for key in ("name", "value", "span_name", "tool_name", "labels", "event_index")} == {
        "name": "booking_confirmed", "value": 1, "span_name": "function_tool", "tool_name": "place_order",
        "labels": {"branch": "nasr-city"}, "event_index": 1,
    }
    assert row["trace_url"] == "/sessions/events#trace?span=tool"
    assert "business_id" not in row and "call_id" not in row


def test_large_numeric_ids_stay_distinct(tmp_path):
    """IDs past 2**53 arrive as OTLP int text; parsed through a float they would merge into one."""
    tool = span("function_tool", "tool", 1, "root")
    tool["events"] = [
        event(*booking(("finchvox.measurement.value", {"int_value": "1"}),
                       ("finchvox.measurement.id", {"int_value": order})))
        for order in ("9007199254740992", "9007199254740993")
    ]
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "orders", span("agent_session", "root"), tool).is_success
        ready_catalog(client)
        response = client.post(f"{PREFIX}/query", json={
            "dataset": "measurements", **ZIP_WINDOW,
            "metrics": [{"function": "count_distinct", "field": "business_id", "name": "orders"}],
        })
    assert response.json()["groups"][0]["metrics"] == {"orders": 2}


def attribute(key, **value):
    return KeyValue(key=key, value=AnyValue(**value))


def measurement_event(target, name, value, *, business_id=None, branch=None, time):
    attributes = [attribute(measurements.NAME, string_value=name), attribute(measurements.VALUE, int_value=value)]
    if business_id:
        attributes.append(attribute(measurements.ID, string_value=business_id))
    if branch:
        attributes.append(attribute(f"{label_rules.PREFIX}branch", string_value=branch))
    target.events.add(time_unix_nano=time, name=measurements.EVENT_NAME, attributes=attributes)


def booked_call(index, branch, *, retried_after_the_window=False, corrected=False):
    """A call whose tool confirms order O301, optionally recorded again in on_session_end."""
    job = f"AJ_booking_{index}"
    conversation = ExportTraceServiceRequest()
    spans = conversation.resource_spans.add().scope_spans.add().spans
    trace_id, root = bytes([index]) * 16, bytes([index, 1]) * 4
    start = START + index * SECOND
    spans.add(trace_id=trace_id, span_id=root, name="agent_session", start_time_unix_nano=start,
              end_time_unix_nano=start + 4 * SECOND, attributes=[attribute("job_id", string_value=job)])
    tool = spans.add(trace_id=trace_id, span_id=bytes([index, 2]) * 4, parent_span_id=root, name="function_tool",
                     start_time_unix_nano=start + 1, end_time_unix_nano=start + SECOND,
                     attributes=[attribute("lk.function_tool.name", string_value="place_order")])
    measurement_event(tool, "booking_confirmed", 1, business_id="O301", branch=branch, time=start + 2)
    if corrected:
        # A second kind of event: no Finchvox change, no definition, just a new name.
        measurement_event(tool, "readback_corrected", 2, time=start + 3)
    payloads = [conversation.SerializeToString()]
    if retried_after_the_window:
        shutdown = ExportTraceServiceRequest()
        shutdown_spans = shutdown.resource_spans.add().scope_spans.add().spans
        shutdown_trace, shutdown_root = bytes([index + 100]) * 16, bytes([index, 3]) * 4
        shutdown_spans.add(trace_id=shutdown_trace, span_id=shutdown_root, name="job_shutdown",
                           start_time_unix_nano=start + 5 * SECOND, end_time_unix_nano=start + 70 * SECOND,
                           attributes=[attribute("lk.job_id", string_value=job)])
        hook = shutdown_spans.add(trace_id=shutdown_trace, span_id=bytes([index, 4]) * 4,
                                  parent_span_id=shutdown_root, name="on_session_end",
                                  start_time_unix_nano=start + 6 * SECOND, end_time_unix_nano=start + 70 * SECOND)
        # Recorded a minute later, after the question's window has ended.
        measurement_event(hook, "booking_confirmed", 1, business_id="O301", branch=branch, time=start + 60 * SECOND)
        payloads.append(shutdown.SerializeToString())
    return payloads


@pytest.fixture
def bookings(tmp_path):
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        for payload in [*booked_call(1, "nasr-city", retried_after_the_window=True),
                        *booked_call(2, "zamalek", corrected=True)]:
            send(client, "traces", payload)

        def question(**request):
            response = client.post(f"{PREFIX}/query", json={**OTLP_WINDOW, **request}, headers=client.timing)
            return response

        client.question = question
        client.catalog = client.get(f"{PREFIX}/catalog", headers=client.timing).json()
        yield client


def test_a_retry_counts_once_and_one_order_number_counts_per_branch(bookings):
    example = {**bookings.catalog["examples"]["bookings_by_branch"], **OTLP_WINDOW}
    result = bookings.question(**example).json()
    assert [(group["values"], group["metrics"], group["row_count"]) for group in result["groups"]] == [
        # Two events for one order in one call: the tool's, and on_session_end's after the window ended.
        ({"labels.branch": "nasr-city"}, {"bookings": 1, "calls": 1}, 2),
        ({"labels.branch": "zamalek"}, {"bookings": 1, "calls": 1}, 1),
    ]
    # Across branches the same order number is one ID, which is why the workflow says to group by its scope.
    assert result["totals"]["metrics"] == {"bookings": 1, "calls": 2}
    assert result["coverage"] == {"calls_active": 2, "calls_with_rows": 2}


def test_a_second_measurement_needs_no_code_change(bookings):
    names = bookings.question(**{**bookings.catalog["examples"]["measurement_names"], **OTLP_WINDOW}).json()
    assert [(group["values"]["name"], group["metrics"]) for group in names["groups"]] == [
        ("booking_confirmed", {"events": 3, "distinct_ids": 1, "calls": 2}),
        ("readback_corrected", {"events": 1, "distinct_ids": 0, "calls": 1}),
    ]
    corrected = bookings.question(
        dataset="measurements", filters=[{"field": "name", "op": "eq", "value": "readback_corrected"}],
        metrics=[{"function": "sum", "field": "value"}, {"function": "slowest", "field": "value", "n": 1}],
    ).json()
    [group] = corrected["groups"]
    assert group["metrics"]["sum_value"] == {"value": 2, "measured": 1, "of": 1}
    [example] = group["metrics"]["slowest_value"]
    assert example["url"].endswith(f"#trace?span={bytes([2, 2]).hex() * 4}")


@pytest.mark.parametrize("request_body", [
    {"filters": [{"field": "business_id", "op": "eq", "value": "O301"}]},
    {"metrics": [{"function": "count"}], "group_by": ["business_id"]},
    {"metrics": [{"function": "count", "field": "business_id"}]},
    {"metrics": [{"function": "share", "field": "business_id", "op": "eq", "value": "O301"}]},
    {"metrics": [{"function": "count_distinct", "field": "labels.branch", "name": "branches"}]},
    {"metrics": [{"function": "count"}], "group_by": ["labels"]},
    {"metrics": [{"function": "count"}], "group_by": ["labels.Branch"]},
    {"filters": [{"field": "labels", "op": "eq", "value": "x"}]},
    {"sort": {"field": "business_id"}},
])
def test_the_business_id_is_only_counted_and_labels_only_by_key(bookings, request_body):
    assert bookings.question(dataset="measurements", **request_body).status_code == 400


def test_a_label_filters_and_counts_like_a_field(bookings):
    result = bookings.question(
        dataset="measurements", filters=[{"field": "labels.branch", "op": "eq", "value": "zamalek"}],
        metrics=[{"function": "count"},
                 {"function": "share", "field": "labels.branch", "op": "eq", "value": "zamalek", "name": "zamalek"}],
    ).json()
    [group] = result["groups"]
    assert group["metrics"] == {"count": 1, "zamalek": {"share": 1.0, "matching": 1, "of": 1}}
    everything = bookings.question(dataset="measurements", metrics=[
        {"function": "share", "field": "labels.branch", "op": "eq", "value": "zamalek", "name": "zamalek"},
        {"function": "share", "field": "labels.branch", "op": "is_null", "name": "unlabelled"},
    ]).json()["groups"][0]["metrics"]
    # As for any field, a comparison counts out of the rows that have the label; a null test out of all rows.
    assert everything == {"zamalek": {"share": 1 / 3, "matching": 1, "of": 3},
                          "unlabelled": {"share": 0.25, "matching": 1, "of": 4}}


@pytest.fixture
def tracer():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    yield provider.get_tracer("finchvox-test"), exporter
    provider.shutdown()


@pytest.mark.parametrize("step", ["function_tool", "on_session_end"])
def test_the_helper_adds_the_event_to_the_running_step(tracer, step):
    tracer, exporter = tracer
    with tracer.start_as_current_span(step):
        assert record_measurement("booking_confirmed", 1, id="O301", unit="order", labels={"branch": "nasr-city"})
    [finished] = exporter.get_finished_spans()
    [added] = finished.events
    assert added.name == "finchvox.measurement"
    assert dict(added.attributes) == {
        "finchvox.measurement.name": "booking_confirmed", "finchvox.measurement.value": 1,
        "finchvox.measurement.id": "O301", "finchvox.measurement.unit": "order",
        "finchvox.label.branch": "nasr-city",
    }


def test_the_helper_warns_and_never_raises(tracer, caplog, monkeypatch):
    tracer, _ = tracer
    with caplog.at_level(logging.WARNING, logger="finchvox.livekit"):
        assert not record_measurement("booking_confirmed", 1)  # No span is running.
        with tracer.start_as_current_span("function_tool") as step:
            assert not record_measurement("Booking Confirmed", 1)
            assert record_measurement("booking_confirmed", 1, labels={"Branch": "kitchen"})

            def broken(*args, **kwargs):
                raise RuntimeError("exporter bug")

            monkeypatch.setattr(step, "add_event", broken)
            assert not record_measurement("booking_confirmed", 1)
    messages = [record.getMessage() for record in caplog.records]
    assert "no recording span" in messages[0]
    assert "would skip" in messages[1]
    assert "drop label(s) Branch" in messages[2]
    assert "Could not record" in messages[3]


def test_livekits_privacy_filter_keeps_the_event():
    """With allow_pii=False LiveKit strips lk.pii.* attributes; the measurement has none, so it is kept."""
    pii = pytest.importorskip("livekit.agents.telemetry.pii")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(pii._PIIFilteringSpanProcessor(allow_pii=False))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("finchvox-test").start_as_current_span(
        "function_tool", attributes={"lk.pii.user_transcript": "my number is ..."},
    ):
        assert record_measurement("booking_confirmed", 1, id="O301", labels={"branch": "nasr-city"})
    [finished] = exporter.get_finished_spans()
    provider.shutdown()
    assert "lk.pii.user_transcript" not in finished.attributes  # The filter is active.
    [kept] = finished.events
    assert kept.attributes["finchvox.measurement.id"] == "O301"
