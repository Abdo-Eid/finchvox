"""Questions with metrics: calculations chosen when asked, with coverage and evidence links."""

import threading
from dataclasses import replace

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

from finchvox import analysis_query
from finchvox.analysis_query import query
from finchvox.analysis_schema import DATASETS
from finchvox.analysis_types import QueryRequest, QueryTooSlow
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for
from tests.test_analysis_records import (
    ORIGIN,
    PREFIX,
    WINDOW,
    analysis_client,
    ready_catalog,
    report_reply,
    restarted_reply_report,
    span,
    upload_trace,
)
from tests.test_duckdb_livekit import JOB, START, send, traces
from tests.test_duckdb_livekit import WINDOW as LIVEKIT_WINDOW

SECOND = 1_000_000_000
HEARD = [
    {"field": "role", "op": "eq", "value": "agent"},
    {"field": "status", "op": "eq", "value": "spoken"},
    {"field": "has_text", "op": "eq", "value": True},
    {"field": "after_caller_spoke", "op": "eq", "value": True},
]


def said(text):
    return ("lk.pii.user_transcript", {"string_value": text})


def replied(text, seconds=None):
    attributes = [("lk.pii.response.text", {"string_value": text})]
    return attributes + ([("lk.e2e_latency", {"double_value": seconds})] if seconds is not None else [])


def call(release, *turns):
    """A call on one release: a session span, then caller and agent turns a second apart."""
    def at(index, name, span_id, attributes):
        return span(name, span_id, index * SECOND, "root", attributes, service="voice", version=release)
    return [span("agent_session", "root", service="voice", version=release),
            *(at(index + 1, *turn) for index, turn in enumerate(turns))]


def ask(client, dataset, **request):
    response = client.post(f"{PREFIX}/query", json={"dataset": dataset, **WINDOW, **request})
    return response


def answer(client, dataset, **request):
    response = ask(client, dataset, **request)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def releases(tmp_path):
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "call-a", *call(
            "r1",
            ("user_turn", "a1", [said("One chicken")]),
            ("agent_turn", "a2", replied("Anything else?", 1.0)),
            ("user_turn", "a3", [said("A drink")]),
            ("agent_turn", "a4", replied("Got it", 4.0)),
            ("agent_turn", "a5", []),  # A tool-only turn: spoken, but nothing the caller heard.
            ("user_turn", "a6", [said("zero 17")]),
            ("agent_turn", "a7", replied("Thanks")),  # Heard, but LiveKit didn't time it.
        )).is_success
        assert upload_trace(client, "call-b", *call(
            "r2",
            ("user_turn", "b1", [said("Hello")]),
            ("agent_turn", "b2", replied("Hi", 2.0)),
            ("user_turn", "b3", [said("One wrap")]),
            ("agent_turn", "b4", replied("Done", 4.0)),
        )).is_success
        assert upload_trace(client, "call-c", *call("r2")).is_success  # Active, but no replies.
        ready_catalog(client)
        yield client


def test_metrics_by_release_with_totals_coverage_and_links(releases):
    result = answer(releases, "turns", filters=HEARD, group_by=["service_version"], totals=True, metrics=[
        {"function": "count", "name": "heard"},
        {"function": "share", "field": "reply_latency_ms", "op": "not_null", "name": "timed"},
        {"function": "p50", "field": "reply_latency_ms"},
        {"function": "share", "field": "reply_latency_ms", "op": "gt", "value": 3000, "name": "over_3s"},
        {"function": "slowest", "field": "reply_latency_ms", "n": 2},
    ])
    r1, r2 = result["groups"]
    assert r1["values"] == {"service_version": "r1"}
    assert r1["metrics"]["heard"] == 3  # The tool-only turn has no text, so it is not a heard reply.
    assert r1["metrics"]["timed"] == {"share": 2 / 3, "matching": 2, "of": 3}
    # Out of the timed replies only: an untimed reply is not counted as "under 3 s".
    assert r1["metrics"]["over_3s"] == {"share": 0.5, "matching": 1, "of": 2}
    assert r1["metrics"]["p50_reply_latency_ms"] == {"value": 1000, "measured": 2, "of": 3}
    assert [(example["span_id"], example["value"], example["url"])
            for example in r1["metrics"]["slowest_reply_latency_ms"]] == [
        ("a4", 4000, "/sessions/call-a#trace?span=a4"), ("a2", 1000, "/sessions/call-a#trace?span=a2"),
    ]
    assert r1["coverage"] == {"calls_with_rows": 1, "calls_active": 1}
    assert r2["coverage"] == {"calls_with_rows": 1, "calls_active": 2}  # call-c had no reply.
    totals = result["totals"]
    assert totals["metrics"]["heard"] == result["total_count"] == 5
    # Two replies tie at 4 s: the order is fixed by call and turn, so a re-run gives the same links.
    assert [(example["session_id"], example["span_id"]) for example in totals["metrics"]["slowest_reply_latency_ms"]] == [
        ("call-a", "a4"), ("call-b", "b4"),
    ]
    assert totals["coverage"] == {"calls_with_rows": 2, "calls_active": 3}
    assert result["coverage"] == {"calls_active": 3, "calls_with_rows": 2}
    examples_only = answer(releases, "turns", filters=HEARD, group_by=["service_version"], totals=True, metrics=[
        {"function": "slowest", "field": "reply_latency_ms", "n": 2},
    ])["totals"]
    assert examples_only["coverage"] == totals["coverage"]
    assert examples_only["metrics"] == {"slowest_reply_latency_ms": totals["metrics"]["slowest_reply_latency_ms"]}


def test_one_group_without_group_by_and_ranked_calls(releases):
    [everything] = answer(releases, "calls", metrics=[{"function": "count"}])["groups"]
    assert (everything["values"], everything["metrics"]) == ({}, {"count": 3})
    ranked = answer(releases, "turns", filters=HEARD, group_by=["session_id"], limit=5, sort={"field": "heard"},
                    metrics=[{"function": "count", "name": "heard"}])
    assert [(group["values"]["session_id"], group["metrics"]["heard"]) for group in ranked["groups"]] == [
        ("call-a", 3), ("call-b", 2),
    ]


def test_aggregate_values_include_counts_and_keep_numeric_order(releases):
    result = answer(
        releases, "turns", filters=HEARD, group_by=["service_version"], totals=True,
        sort={"field": "avg_reply_latency_ms"}, metrics=[
            {"function": function, "field": "reply_latency_ms"}
            for function in ("sum", "avg", "min", "max", "p95")
        ],
    )
    assert result["period"] == WINDOW
    r2, r1 = result["groups"]
    assert r2["values"]["service_version"] == "r2"
    assert r1["metrics"] == {
        f"{name}_reply_latency_ms": {"value": value, "measured": 2, "of": 3}
        for name, value in {"sum": 5000, "avg": 2500, "min": 1000, "max": 4000, "p95": 4000}.items()
    }
    assert r1["warnings"] and result["totals"]["warnings"]
    [empty] = answer(releases, "turns", filters=[*HEARD, {
        "field": "reply_latency_ms", "op": "is_null",
    }], metrics=[{"function": "avg", "field": "reply_latency_ms"}])["groups"]
    assert empty["metrics"]["avg_reply_latency_ms"] == {"value": None, "measured": 0, "of": 1}
    assert empty["warnings"]


def test_catalog_subset_and_field_suggestions(releases):
    response = releases.get(f"{PREFIX}/catalog", params={"dataset": "turns"})
    assert response.status_code == 200
    catalog = response.json()
    assert catalog["version"] == 3
    assert list(catalog["datasets"]) == ["turns"]
    assert catalog["examples"] and all(example["dataset"] == "turns" for example in catalog["examples"].values())
    response = ask(releases, "turns", filters=[{"field": "model_name", "op": "eq", "value": "private value"}])
    assert response.status_code == 400
    assert "request_model" in response.json()["detail"] and "spans" in response.json()["detail"]
    assert "private value" not in response.text


@pytest.mark.parametrize(("request_body", "status"), [
    ({"metrics": [{"function": "count"}], "totals": True}, 422),  # totals without group_by
    ({"metrics": [{"function": "count"}], "sort": {"field": "count"}}, 422),  # nothing to order without groups
    ({"group_by": ["service_version"]}, 422),  # group_by without metrics
    ({"metrics": [{"function": "count"}, {"function": "count"}]}, 422),  # duplicate names
    ({"metrics": [{"function": "share", "field": "reply_latency_ms"}]}, 422),  # share without a condition
    ({"metrics": [{"function": "p95"}]}, 422),  # a percentile without a field
    ({"metrics": [{"function": "count", "name": "Bad Name"}]}, 422),
    ({"metrics": [{"function": "p95", "field": "role"}]}, 400),  # not a number
    ({"metrics": [{"function": "count_distinct", "field": "reply_latency_ms"}]}, 400),
    ({"metrics": [{"function": "count"}], "group_by": ["session_id"]}, 400),  # one group per call, unranked
    ({"metrics": [{"function": "count"}], "group_by": ["session_id"], "sort": {"field": "count"}, "limit": 51}, 400),
    ({"metrics": [{"function": "count"}], "group_by": ["call_id"], "sort": {"field": "count"}, "limit": 5}, 400),
    ({"metrics": [{"function": "slowest", "field": "reply_latency_ms"}], "group_by": ["role"],
      "sort": {"field": "slowest_reply_latency_ms"}}, 400),
    ({"metrics": [{"function": "count"}], "group_by": ["role"], "sort": {"field": "reply_latency_ms"}}, 400),
])
def test_questions_outside_the_catalog_are_refused(releases, request_body, status):
    response = ask(releases, "turns", **request_body)
    assert response.status_code == status
    assert response.json()["code"] == {400: "invalid_question", 422: "invalid_request"}[status]


def test_a_question_past_the_time_limit_says_so_in_its_code(releases, monkeypatch):
    def too_slow(*_, **__):
        raise QueryTooSlow

    monkeypatch.setattr(analysis_query.SQLAnalysisReader, "query", too_slow)
    response = ask(releases, "turns")
    assert response.status_code == 422  # Same status as a malformed request; the code tells them apart.
    assert response.json()["code"] == "query_too_slow"
    assert "shorter time window" in response.json()["detail"]


def test_an_unlinked_timing_is_an_example_without_a_link(tmp_path):
    with analysis_client(tmp_path) as client:
        spans = [span("agent_session", "root"), span("agent_turn", "unmeasured", 2, "root")]
        assert upload_trace(client, "report-only", *spans, report=report_reply(1.5)).is_success
        ready_catalog(client)
        [example] = answer(client, "turns", metrics=[{"function": "slowest", "field": "reply_latency_ms"}])[
            "groups"][0]["metrics"]["slowest_reply_latency_ms"]
    assert (example["session_id"], example["span_id"], example["value"], example["url"]) == (
        "report-only", None, 1500, None,
    )


def test_the_catalog_example_counts_replies_as_replay_does(tmp_path):
    spans = [
        span("agent_session", "root", service="voice"),
        span("user_turn", "order", 1 * SECOND, "root", [said("One chicken")]),
        span("agent_turn", "timed", 2 * SECOND, "root", replied("Anything else?", 1.5)),
        span("user_turn", "number", 3 * SECOND, "root", [said("zero 17")]),
        span("agent_turn", "restarted", 4 * SECOND, "root", replied("Got it")),
    ]
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "restart", *spans, report=restarted_reply_report(ORIGIN // SECOND)).is_success
        catalog = ready_catalog(client)
        example = {**catalog["examples"]["reply_time_by_release"], **WINDOW}
        [group] = answer(client, **example)["groups"]
        replay = client.get("/api/sessions/restart/metrics").json()["user_bot_latency"]
        assert group["metrics"]["heard_replies"] == replay["reply_count"] == 2
        assert group["metrics"]["timed"]["matching"] == replay["timed_reply_count"] == 1
        [untimed] = answer(client, **{**catalog["examples"]["untimed_replies"], **WINDOW})["groups"]
        assert round(untimed["metrics"]["max_estimated_reply_latency_ms"]["value"]) == 2500


def otlp_call():
    """One LiveKit call uploaded as it arrives: its conversation trace, then a separate shutdown trace."""
    def attribute(key, **value):
        return KeyValue(key=key, value=AnyValue(**value))

    conversation = ExportTraceServiceRequest()
    spans = conversation.resource_spans.add().scope_spans.add().spans
    trace_id, root, turn = b"\x11" * 16, b"\x01" * 8, b"\x02" * 8
    spans.add(trace_id=trace_id, span_id=root, name="agent_session",
              start_time_unix_nano=START, end_time_unix_nano=START + 6 * SECOND,
              attributes=[attribute("job_id", string_value=JOB)])
    spans.add(trace_id=trace_id, span_id=turn, parent_span_id=root, name="agent_turn",
              start_time_unix_nano=START + 1, end_time_unix_nano=START + 2 * SECOND,
              attributes=[attribute("lk.e2e_latency", double_value=1.5)])
    spans.add(trace_id=trace_id, span_id=b"\x03" * 8, parent_span_id=turn, name="llm_request",
              start_time_unix_nano=START + 2, end_time_unix_nano=START + SECOND, attributes=[
                  attribute("gen_ai.request.model", string_value="synthetic-model"),
                  # Integers arrive in OTLP JSON as text: "120".
                  attribute("gen_ai.usage.input_tokens", int_value=120),
                  attribute("gen_ai.usage.output_tokens", int_value=30),
              ])
    for span_id, offset, failed in ((b"\x04" * 8, 3, True), (b"\x05" * 8, 4, False)):
        spans.add(trace_id=trace_id, span_id=span_id, parent_span_id=turn, name="function_tool",
                  start_time_unix_nano=START + offset, end_time_unix_nano=START + offset + 1, attributes=[
                      attribute("lk.function_tool.name", string_value="place_order"),
                      attribute("lk.function_tool.is_error", bool_value=failed),
                  ])
    shutdown = ExportTraceServiceRequest()
    shutdown.resource_spans.add().scope_spans.add().spans.add(
        trace_id=b"\x22" * 16, span_id=b"\x06" * 8, name="job_shutdown",
        start_time_unix_nano=START + 7 * SECOND, end_time_unix_nano=START + 8 * SECOND,
        attributes=[attribute("lk.job_id", string_value=JOB)],
    )
    return conversation.SerializeToString(), shutdown.SerializeToString()


def test_every_catalog_example_answers_a_call_with_a_separate_shutdown_trace(tmp_path):
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        for payload in otlp_call():
            send(client, "traces", payload)

        def question(**request):
            response = client.post(f"{PREFIX}/query", json={**request, **LIVEKIT_WINDOW}, headers=client.timing)
            assert response.status_code == 200, (request, response.text)
            return response.json()

        catalog = client.get(f"{PREFIX}/catalog", headers=client.timing).json()
        for name, example in catalog["examples"].items():
            assert question(**example)["index"]["ready"], name

        calls = question(dataset="calls")
        assert calls["total_count"] == 1  # Two traces, one call.
        assert calls["rows"][0]["trace_count"] == 2
        counted = question(dataset="calls", metrics=[{"function": "count"}])
        assert counted["coverage"] == {"calls_active": 1, "calls_with_rows": 1}
        [shutdown] = question(dataset="spans", filters=[{"field": "name", "op": "eq", "value": "job_shutdown"}])["rows"]
        assert shutdown["call_start"] == calls["rows"][0]["start_time"]  # The shutdown trace belongs to the call's window.

        [model] = question(**catalog["examples"]["tokens_by_model"])["groups"]
        assert model["values"]["request_model"] == "synthetic-model"
        assert model["metrics"] == {
            "requests": 1,
            "sum_input_tokens": {"value": 120, "measured": 1, "of": 1},
            "sum_output_tokens": {"value": 30, "measured": 1, "of": 1},
        }
        outcomes = question(**catalog["examples"]["tool_outcomes_by_name"])["groups"]
        assert [(group["values"], group["metrics"]["count"]) for group in outcomes] == [
            ({"tool_name": "place_order", "is_error": False}, 1),
            ({"tool_name": "place_order", "is_error": True}, 1),
        ]


def test_a_slow_question_is_stopped_while_uploads_keep_committing(tmp_path, monkeypatch):
    capture = DuckDBCapture(tmp_path)
    slow = "SELECT 'x' AS call_id, range AS start_time FROM range(4000000000)"
    monkeypatch.setitem(DATASETS, "calls", replace(DATASETS["calls"], source=slow))
    monkeypatch.setattr(analysis_query, "QUERY_TIME_LIMIT_MS", 300)
    request = QueryRequest.model_validate({
        "dataset": "calls", "from": "1970-01-01T00:00:00Z", "to": "1970-01-02T00:00:00Z",
        "metrics": [{"function": "count_distinct", "field": "call_id"}],
    })
    outcome = {}

    def ask_slowly():
        try:
            query(capture, request)
        except QueryTooSlow:
            outcome["stopped"] = True

    try:
        asking = threading.Thread(target=ask_slowly)
        asking.start()
        capture.export_traces(ExportTraceServiceRequest.FromString(traces()))
        asking.join(30)
        assert outcome == {"stopped": True}
        with capture.read() as db:
            assert db.execute("SELECT count(*) FROM analysis.traces").fetchone() == (1,)
    finally:
        capture.close()
