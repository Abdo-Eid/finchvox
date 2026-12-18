"""Analysis uses the same saved evidence as replay, from capture through query."""

import io
import json
import time
import zipfile

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from finchvox.adapters import LiveKitAdapter
from finchvox.analysis_records import build_analysis_records
from finchvox.call_catalog import deployment_storage_id
from finchvox.metrics import Metrics
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for

ORIGIN = 1_790_000_000_000_000_000
PREFIX = "/api/v1"
TIMED = [{"field": "reply_latency_ms", "op": "not_null"}]
COUNT = [{"function": "count"}]
WINDOW = {"from": "2026-09-21T14:13:20Z", "to": "2026-09-21T14:13:25Z"}


def span(name, span_id, offset=0, parent=None, attributes=(), *, service=None, version="0.5.0"):
    result = {
        "name": name,
        "span_id_hex": span_id,
        "parent_span_id_hex": parent,
        "start_time_unix_nano": str(ORIGIN + offset),
        "end_time_unix_nano": str(ORIGIN + offset + 1_000_000),
        "attributes": [{"key": key, "value": value} for key, value in attributes],
    }
    if service:
        result["resource"] = {"attributes": [
            {"key": "service.name", "value": {"string_value": service}},
            {"key": "service.version", "value": {"string_value": version}},
        ]}
    return result


def report_reply(seconds, text="Synthetic reply"):
    return {"chat_history": {"items": [{
        "type": "message",
        "role": "assistant",
        "content": [text],
        "created_at": ORIGIN // 1_000_000_000 + 2,
        "metrics": {"e2e_latency": seconds},
    }]}}


def test_records_match_replay_and_count_each_saved_step_once():
    spans = [
        span("agent_session", "root", service="test-agent"),
        span("agent_turn", "zero", 1, "root", [("lk.e2e_latency", {"double_value": 0.0})]),
        span("agent_turn", "slow", 2, "root", [("lk.e2e_latency", {"double_value": 3.52})]),
        span("agent_turn", "unmeasured", 3, "root"),
        span("function_tool", "failed", 4, "root", [
            ("lk.function_tool.is_error", {"bool_value": True}),
            ("lk.pii.function_tool.arguments", {"string_value": "private arguments"}),
        ]),
        span("function_tool", "retry", 5, "root"),
    ]
    saved = spans + [spans[2], spans[4]]
    records = build_analysis_records("demo-a", saved, report_reply(8))
    replay = Metrics(LiveKitAdapter().normalize_spans(saved)).get_user_bot_latency_series()

    assert records.trace.service_name == "test-agent"
    assert records.trace.service_version == "0.5.0"
    assert records.trace.start_time == ORIGIN
    assert records.trace.duration_ms == 1.000005
    # Every agent turn is a row, timed or not; each saved step once.
    assert [row.span_id for row in records.turns] == ["zero", "slow", "unmeasured"]
    timed = [row for row in records.turns if row.reply_latency_ms is not None]
    assert len(timed) == replay.stats.count == 2
    assert max(row.reply_latency_ms for row in timed) == replay.stats.max_ms == 3520
    assert [row.reply_latency_ms for row in timed] == [0, 3520]
    assert timed[0].started_at == ORIGIN + 1
    assert {row.reply_latency_source for row in timed} == {"span"}
    assert [row.name for row in records.spans if row.is_error] == ["function_tool"]
    assert "private arguments" not in repr(records)


def test_reply_count_shows_replies_livekit_did_not_time():
    def said(text):
        return ("lk.pii.user_transcript", {"string_value": text})

    def replied(text):
        return ("lk.pii.response.text", {"string_value": text})

    timed = ("lk.e2e_latency", {"double_value": 1.8})
    interrupted = ("lk.interrupted", {"bool_value": True})
    spans = [
        span("agent_session", "root"),
        span("agent_turn", "greeting", 1, "root", [replied("Welcome")]),
        span("user_turn", "order", 2, "root", [said("One chicken")]),
        span("agent_turn", "timed", 3, "root", [replied("Anything else?"), timed]),
        span("user_turn", "number", 4, "root", [said("zero 17")]),
        # A draft dropped before playing, and a reply cut off after 0.17 s that
        # LiveKit still timed: neither is a reply the caller heard in full.
        span("agent_turn", "draft", 5, "root", [
            replied("Go on"), interrupted, ("lk.playout.position", {"double_value": 0.0}),
        ]),
        span("agent_turn", "cut", 6, "root", [
            replied("Got"), interrupted, timed, ("lk.playout.position", {"double_value": 0.17}),
        ]),
        span("agent_turn", "restarted", 7, "root", [replied("Got it")]),
        span("agent_turn", "tool-only", 8, "root"),
    ]

    metrics = Metrics(LiveKitAdapter().normalize_spans(spans))
    series = metrics.get_user_bot_latency_series().to_dict()

    # stats.count stays every LiveKit measurement, matching the analysis index.
    assert series["stats"]["count"] == 2
    assert (series["timed_reply_count"], series["reply_count"]) == (1, 2)
    assert metrics.to_dict()["turn_counts"] == {
        "caller": 2, "spoken": 3, "partly_played": 1, "abandoned": 1,
        "without_speech": 1, "replies": 2, "timed_replies": 1,
    }


def test_unmeasured_reply_is_estimated_from_report_speech_times_outside_the_stats():
    def message(role, at, **metrics):
        return {"role": role, "content": role, "timestamp": ORIGIN + int(at * 1e9),
                "metrics": metrics, "span_ids": [f"{role}-{at}"]}

    seconds = ORIGIN / 1e9
    report = [
        message("assistant", 1, started_speaking_at=seconds + 1),  # greeting: not a reply
        message("user", 5, stopped_speaking_at=seconds + 5.0),
        message("assistant", 6, e2e_latency=1.5, started_speaking_at=seconds + 6.5),
        message("user", 9, stopped_speaking_at=seconds + 9.0),
        message("user", 11, stopped_speaking_at=seconds + 11.0),  # the late fragment counts
        message("assistant", 12, started_speaking_at=seconds + 13.5),
    ]
    spans = [span("agent_turn", "timed", 6, attributes=[("lk.e2e_latency", {"double_value": 1.5})])]

    series = Metrics(LiveKitAdapter().normalize_spans(spans), report_messages=report).get_user_bot_latency_series()

    assert [round(point.latency_ms) for point in series.estimated_points] == [2500]
    assert series.estimated_points[0].span_id == "assistant-12"
    assert series.stats.count == 1 and series.stats.max_ms == 1500


def restarted_reply_report(seconds, job_id=None):
    """A timed reply, then one LiveKit did not time, which started 2.5 s after the caller stopped."""
    def message(role, text, created, **metrics):
        return {"type": "message", "role": role, "content": [text], "created_at": seconds + created,
                "metrics": metrics}

    report = {"chat_history": {"items": [
        message("user", "One chicken", 1.2, stopped_speaking_at=seconds + 1.0),
        message("assistant", "Anything else?", 2.1, e2e_latency=1.5, started_speaking_at=seconds + 2.5),
        message("user", "zero 17", 3.2, stopped_speaking_at=seconds + 3.0),
        message("assistant", "Got it", 4.1, started_speaking_at=seconds + 5.5),
    ]}}
    return {**report, "job_id": job_id} if job_id else report


def test_untimed_reply_is_estimated_and_counted_apart_from_measurements():
    def said(text):
        return ("lk.pii.user_transcript", {"string_value": text})

    def replied(text):
        return ("lk.pii.response.text", {"string_value": text})

    second = 1_000_000_000
    spans = [
        span("agent_session", "root"),
        span("user_turn", "order", 1 * second, "root", [said("One chicken")]),
        span("agent_turn", "timed", 2 * second, "root", [
            replied("Anything else?"), ("lk.e2e_latency", {"double_value": 1.5}),
        ]),
        span("user_turn", "number", 3 * second, "root", [said("zero 17")]),
        span("agent_turn", "restarted", 4 * second, "root", [replied("Got it")]),
    ]

    records = build_analysis_records("restart", spans, restarted_reply_report(ORIGIN // second))

    assert [row.role for row in records.turns] == ["caller", "agent", "caller", "agent"]
    heard = [row for row in records.turns
             if row.role == "agent" and row.status == "spoken" and row.after_caller_spoke]
    # Two replies heard, one timed; the estimate stays in its own column.
    assert [(row.span_id, row.reply_latency_ms, row.reply_latency_source) for row in heard] == [
        ("timed", 1500, "span"), ("restarted", None, None),
    ]
    assert heard[0].estimated_reply_latency_ms is None
    assert round(heard[1].estimated_reply_latency_ms) == 2500


def test_report_fallback_counts_without_inventing_a_saved_turn():
    spans = [
        span("agent_session", "root"),
        span("agent_turn", "unmeasured", 2, "root", [
            ("lk.e2e_latency", {"double_value": -1.0}),
        ]),
    ]
    records = build_analysis_records("demo-b", spans, report_reply(0))
    [unmeasured, unlinked] = records.turns
    assert (unmeasured.span_id, unmeasured.reply_latency_ms) == ("unmeasured", None)
    # The report timing could not be paired with a turn: kept as its own row, a measured zero.
    assert (unlinked.span_id, unlinked.role, unlinked.status) == (None, "agent", None)
    assert (unlinked.reply_latency_ms, unlinked.reply_latency_source) == (0, "livekit_session_report")
    assert unlinked.started_at == ORIGIN + 2_000_000_000

    records = build_analysis_records("demo-b", spans, None)
    assert [(row.span_id, row.reply_latency_ms) for row in records.turns] == [("unmeasured", None)]


@pytest.mark.parametrize("name", ["agent_turn", "turn"])
def test_report_measurement_can_cite_an_unambiguously_matched_reply_span(name):
    spans = [
        span("agent_session", "root"),
        span(name, "reply", 2, "root", [
            ("lk.pii.response.text", {"string_value": "Synthetic reply"}),
        ], service="voice-agent"),
    ]
    records = build_analysis_records("demo-c", spans, report_reply(1.5))
    [reply] = records.turns
    assert (reply.span_id, reply.reply_latency_ms, reply.reply_latency_source) == (
        "reply", 1500, "livekit_session_report",
    )
    assert reply.service_name == "voice-agent"  # The turn's own service, now that the timing is on its row.


def test_missing_timestamp_and_unsupported_trace_are_distinct():
    turn = span("agent_turn", "reply", attributes=[("lk.e2e_latency", {"double_value": 2.0})])
    del turn["start_time_unix_nano"]
    records = build_analysis_records("untimed", [turn], None)
    assert records.trace.start_time is None
    assert records.trace.duration_ms is None
    [row] = records.turns
    assert (row.reply_latency_ms, row.started_at) == (2000, None)
    assert records.spans[0].start_time is None
    chart = Metrics(LiveKitAdapter().normalize_spans([turn])).get_user_bot_latency_series()
    assert chart.stats.count == 1
    assert chart.stats.max_ms == 2000
    assert chart.data_points == []
    assert build_analysis_records("pipecat", [span("conversation", "root")], None) is None


def saved_trace(data_dir, session_id, *spans):
    folder = data_dir / "sessions" / session_id
    folder.mkdir(parents=True, exist_ok=True)
    trace_file = folder / f"trace_{session_id}.jsonl"
    trace_file.write_text("".join(f"{json.dumps(row)}\n" for row in spans), encoding="utf-8")
    return trace_file


def ready_catalog(client, condition=lambda status: True):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        catalog = client.get(f"{PREFIX}/catalog").json()
        if catalog["index"]["ready"] and condition(catalog["index"]):
            return catalog
        time.sleep(0.02)
    pytest.fail(f"Index did not reach expected state: {catalog['index']}")


def query_api(client, dataset, **kwargs):
    result = client.post(f"{PREFIX}/query", json={"dataset": dataset, **WINDOW, **kwargs})
    assert result.status_code == 200, result.text
    return result.json()


def upload_trace(client, session_id, *spans, report=None):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as buffer:
        buffer.writestr(f"{session_id}/trace_{session_id}.jsonl",
                        "".join(f"{json.dumps(row)}\n" for row in spans))
        if report is not None:
            buffer.writestr(f"{session_id}/livekit_report.json", json.dumps(report))
    return client.post("/api/sessions/upload", files={"file": ("session.zip", archive.getvalue())})


def analysis_client(tmp_path):
    """Signed in for replay, with a timing credential for the analysis API."""
    return client_for(UnifiedServer(data_dir=tmp_path), credential="timing")


def test_malformed_archive_cannot_replace_committed_evidence(tmp_path):
    with analysis_client(tmp_path) as client:
        assert ready_catalog(client)
        assert upload_trace(client, "healthy", span("agent_session", "root")).is_success
        assert upload_trace(client, "replaced", span("agent_session", "root")).is_success
        assert query_api(client, "calls")["total_count"] == 2
        assert upload_trace(client, "replaced", span("agent_session", "root"),
                            span(None, "bad")).status_code == 400
        assert {row["session_id"] for row in query_api(client, "calls")["rows"]} == {"healthy", "replaced"}
        assert upload_trace(client, "replaced", span("agent_session", "fixed")).status_code == 200
        assert query_api(client, "calls")["total_count"] == 2


def test_report_targets_exact_trace_even_if_an_alias_differs_only_in_case(tmp_path):
    upper, lower = "AB" * 16, "ab" * 16
    turn = span("agent_turn", "reply", 1, "root", [
        ("lk.pii.response.text", {"string_value": "Synthetic reply"}),
    ])
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, upper, span("agent_session", "root"), turn).is_success
        assert upload_trace(client, lower, span("agent_session", "root"), turn).is_success
        initial = ready_catalog(client)["index"]["revision"]
        # A replacement archive adds the report to the lower-case call only.
        response = upload_trace(client, lower, span("agent_session", "root"), turn, report=report_reply(1.5))
        assert response.status_code == 200
        ready_catalog(client, lambda status: status["revision"] != initial)
        current = query_api(client, "calls")
        assert current["total_count"] == 2
        [reply] = query_api(client, "turns", filters=TIMED)["rows"]
        assert reply["session_id"] == lower
        assert reply["trace_url"] == f"/sessions/{reply['session_id']}#trace?span=reply"
        assert query_api(client, "spans")["total_count"] == 4
        assert client.get(reply["trace_url"].split("#")[0]).status_code == 200
        assert client.delete(f"/api/sessions/{lower}").status_code == 204
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        assert query_api(client, "turns", filters=TIMED)["total_count"] == 0
        assert query_api(client, "calls")["total_count"] == 1


def test_partial_session_does_not_borrow_labels_and_legacy_reply_can_cite_its_span():
    legacy_turn = span("turn", "reply", 2, attributes=[
        ("lk.e2e_latency", {"double_value": 1.5}),
    ], service="voice")
    tool = span("function_tool", "tool", 3, attributes=[
        ("lk.deployment_id", {"string_value": "another-deployment"}),
    ])
    records = build_analysis_records("partial", [legacy_turn, tool], None)
    assert records.trace.service_name == "voice"
    assert records.trace.deployment_id is None
    [reply] = records.turns
    assert (reply.span_id, reply.reply_latency_ms, reply.service_name) == ("reply", 1500, "voice")


def test_discover_search_count_compare_and_open_evidence(tmp_path):
    first = [
        span("agent_session", "root", service="booking"),
        span("agent_turn", "reply", 10, "root", [("lk.e2e_latency", {"double_value": 3.52})],
             service="booking"),
        span("llm_request", "model", 11, "reply", [("lk.response.ttft", {"double_value": 3.2})]),
        span("function_tool", "failed", 12, "root", [("lk.function_tool.is_error", {"bool_value": True})]),
        span("function_tool", "retry", 13, "root"),
    ]

    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "demo-a", *first).is_success
        assert upload_trace(client, "demo-b", span("agent_session", "root", 2, service="support"),
                            span("agent_turn", "reply", 14, "root", [("lk.e2e_latency", {"double_value": 0.0})],
                                 service="support")).is_success
        assert upload_trace(client, "demo-c", span("agent_session", "root", service="support")).is_success
        assert upload_trace(client, "pipecat", span("conversation", "root")).is_success
        catalog = ready_catalog(client)
        assert catalog["datasets"]["calls"]["row_unit"].startswith("call:")
        assert catalog["datasets"]["turns"]["fields"]["reply_latency_ms"]["unit"] == "ms"
        assert catalog["datasets"]["turns"]["fields"]["call_id"]["returned"] is False
        paths = client.get("/openapi.json").json()["paths"]
        assert sorted(route for route in paths if route.startswith(PREFIX)) == [
            f"{PREFIX}/catalog", f"{PREFIX}/query", f"{PREFIX}/sessions/{{session_id}}/audio",
            f"{PREFIX}/sessions/{{session_id}}/exchanges", f"{PREFIX}/sessions/{{session_id}}/spans",
            f"{PREFIX}/sessions/{{session_id}}/spans/{{span_id}}", f"{PREFIX}/sessions/{{session_id}}/summary",
            f"{PREFIX}/sessions/{{session_id}}/transcript",
        ]
        # Every stable JSON answer is described, so a client can be generated from the schema.
        for route in paths:
            if route.startswith(PREFIX) and not route.endswith("/audio"):
                answer = paths[route].get("get", paths[route].get("post"))["responses"]["200"]
                assert answer["content"]["application/json"]["schema"], route
        assert query_api(client, "calls")["total_count"] == 3  # The Pipecat trace is outside analysis.
        rows = query_api(client, "turns", filters=[
            {"field": "reply_latency_ms", "op": "gt", "value": 3000},
        ])
        assert rows["total_count"] == 1
        assert rows["rows"][0]["trace_url"] == "/sessions/demo-a#trace?span=reply"
        assert "call_id" not in rows["rows"][0]
        coverage = query_api(client, "turns", metrics=COUNT, group_by=["reply_latency_source"],
                             filters=[{"field": "role", "op": "eq", "value": "agent"}])
        assert [(group["values"], group["metrics"]) for group in coverage["groups"]] == [
            ({"reply_latency_source": "span"}, {"count": 2}),
        ]
        assert coverage["coverage"] == {"calls_active": 3, "calls_with_rows": 2}
        grouped = query_api(client, "turns", metrics=COUNT, group_by=["service_name", "service_version"],
                            filters=TIMED)
        assert [(group["values"], group["metrics"]["count"], group["coverage"]) for group in grouped["groups"]] == [
            ({"service_name": "booking", "service_version": "0.5.0"}, 1, {"calls_with_rows": 1, "calls_active": 1}),
            # demo-c is a support call with no reply: active, but without a timed row.
            ({"service_name": "support", "service_version": "0.5.0"}, 1, {"calls_with_rows": 1, "calls_active": 2}),
        ]
        support = query_api(client, "turns", filters=[
            {"field": "service_name", "op": "eq", "value": "support"},
        ])
        assert [row["reply_latency_ms"] for row in support["rows"]] == [0]

        errors = query_api(client, "spans", filters=[
            {"field": "category", "op": "eq", "value": "tool"},
            {"field": "is_error", "op": "eq", "value": True},
        ])
        assert errors["total_count"] == 1
        assert errors["rows"][0]["trace_url"] == "/sessions/demo-a#trace?span=failed"
        failure = client.get(f"{PREFIX}/sessions/demo-a/spans/failed").json()
        assert failure["span"]["name"] == "function_tool"
        assert failure["turn"] is None
        reply = client.get(f"{PREFIX}/sessions/demo-a/spans/reply").json()
        assert reply["turn"]["steps"][0]["first_output_ms"] == 3200
        assert reply["turn"]["steps"][0]["trace_url"] == "/sessions/demo-a#trace?span=model"
        trace = client.get(f"{PREFIX}/sessions/demo-a/spans", params={"limit": 2}).json()
        assert [row["span_id"] for row in trace["spans"]] == ["root", "reply"]
        trace2 = client.get(f"{PREFIX}/sessions/demo-a/spans", params={
            "limit": 2, "cursor": trace["next_cursor"],
        }).json()
        assert [row["span_id"] for row in trace2["spans"]] == ["model", "failed"]
        assert trace["total_count"] == trace2["total_count"] == 5


def test_replay_and_analysis_use_the_same_span_timing_and_emitting_service(tmp_path):
    model = span("llm_request", "model", 5, "turn", service="proxy", version="9.4")
    turn = span("agent_turn", "turn", 4, "root", [
        ("lk.e2e_latency", {"double_value": 1.5}),
    ], service="voice-agent", version="2.1")
    tool = span("function_tool", "tool", 6, "turn", service="booking", version="8.1")
    tool["start_time_unix_nano"] = "0"
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "mixed", model, span("agent_session", "root", service="voice-agent",
                                                       version="2.1"), turn, tool).is_success
        ready_catalog(client)
        call = query_api(client, "calls")["rows"][0]
        assert (call["service_name"], call["service_version"]) == ("voice-agent", "2.1")
        measurement = query_api(client, "turns", filters=TIMED)["rows"][0]
        assert (measurement["service_name"], measurement["service_version"]) == ("voice-agent", "2.1")
        reply = client.get(f"{PREFIX}/sessions/mixed/spans/turn").json()
        replay = client.get("/api/sessions/mixed/trace").json()
        indexed = client.get(f"{PREFIX}/sessions/mixed/spans").json()
        replay_by_id = {row["span_id_hex"]: row for row in replay["spans"]}
        indexed_by_id = {row["span_id"]: row for row in indexed["spans"]}
        assert replay["service_name"] == "voice-agent"
        assert reply["span"] == indexed_by_id["turn"]
        for step in reply["turn"]["steps"]:
            assert step == indexed_by_id[step["span_id"]]
            replay_step = replay_by_id[step["span_id"]]
            assert step["duration_ms"] == replay_step["timing"]["duration_ms"]
            assert step["relative_time_ms"] == replay_step["timing"]["relative_time_ms"]
            assert step["service_name"] == replay_step["service_name"]
        assert indexed_by_id["tool"]["duration_ms"] is None
        assert indexed_by_id["tool"]["service_name"] == "booking"
        assert indexed_by_id["model"]["service_name"] == "proxy"
        assert "/api/analysis/v1/catalog" not in client.get("/openapi.json").json()["paths"]


def test_query_window_is_exact_and_cursor_is_bound_to_query_and_revision(tmp_path):
    with analysis_client(tmp_path) as client:
        assert upload_trace(client, "older", span("agent_session", "one", 1)).is_success
        assert upload_trace(client, "newer", span("agent_session", "two", 2)).is_success
        ready_catalog(client)
        first = query_api(client, "calls", limit=1)
        second = query_api(client, "calls", limit=1, cursor=first["next_cursor"])
        assert first["rows"][0]["session_id"] == "newer"
        assert second["rows"][0]["session_id"] == "older"
        assert first["total_count"] == second["total_count"] == 2
        exact = query_api(client, "calls", **{
            "from": "2026-09-21T14:13:20.000000001Z",
            "to": "2026-09-21T14:13:20.000000002Z",
        })
        assert [row["session_id"] for row in exact["rows"]] == ["older"]
        wrong_query = client.post(f"{PREFIX}/query", json={
            "dataset": "calls", **WINDOW, "limit": 2, "cursor": first["next_cursor"],
        })
        assert wrong_query.status_code == 400
        for field, value in [("trace_count", "0"), ("start_time); DROP TABLE spans", 0)]:
            response = client.post(f"{PREFIX}/query", json={
                "dataset": "calls", **WINDOW, "filters": [{"field": field, "op": "eq", "value": value}],
            })
            assert response.status_code == 400
        assert upload_trace(client, "new-archive", span("agent_session", "three", 3)).status_code == 200
        ready_catalog(client, lambda status: status["revision"] != first["index"]["revision"])
        stale = client.post(f"{PREFIX}/query", json={
            "dataset": "calls", **WINDOW, "limit": 1, "cursor": first["next_cursor"],
        })
        assert stale.status_code == 409
        assert query_api(client, "calls", metrics=COUNT)["total_count"] == 3


def test_index_tracks_ingest_late_report_zip_replacement_and_deletion(tmp_path):
    trace_id = "ab" * 16
    job_id = "AJ_index_synthetic"
    session_id = deployment_storage_id("upload:test-worker", trace_id)
    request = ExportTraceServiceRequest()
    resource = request.resource_spans.add()
    scope = resource.scope_spans.add()
    scope.scope.name = "livekit-agents"
    root = scope.spans.add(
        name="agent_session", trace_id=bytes.fromhex(trace_id), span_id=b"\x01" * 8,
        start_time_unix_nano=ORIGIN, end_time_unix_nano=ORIGIN + 1,
    )
    root.attributes.add(key="job_id").value.string_value = job_id
    with analysis_client(tmp_path) as client:
        initial = ready_catalog(client)
        for _ in range(2):
            upload = client.post("/ingest/otlp/v1/traces", content=request.SerializeToString(), headers=client.upload)
            assert upload.status_code == 200
        ready_catalog(client, lambda status: status["revision"] != initial["index"]["revision"])
        current = query_api(client, "spans")
        assert current["total_count"] == 1
        report = client.post("/ingest/v1/livekit/session-report", headers=client.upload, files={
            "report": ("report.json", json.dumps({**report_reply(1.5), "job_id": job_id}), "application/json"),
        })
        assert report.status_code == 202
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        current = query_api(client, "turns", filters=TIMED)
        assert current["rows"][0]["reply_latency_ms"] == 1500
        assert current["rows"][0]["trace_url"] is None  # No turn span to pair the report timing with.

        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as buffer:
            buffer.writestr(f"{session_id}/trace_{session_id}.jsonl",
                            json.dumps({**span("agent_session", "replacement"), "trace_id_hex": trace_id}))
        assert client.post("/api/sessions/upload", files={"file": ("replacement.zip", archive.getvalue())}).status_code == 200
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        current = query_api(client, "spans")
        assert [row["span_id"] for row in current["rows"]] == ["replacement"]
        assert query_api(client, "turns")["total_count"] == 0
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        assert query_api(client, "calls")["total_count"] == 0
        assert client.get(f"{PREFIX}/sessions/{session_id}/spans").status_code == 404


def test_report_after_timed_spans_adds_estimates_to_the_index(tmp_path):
    trace_id = "cd" * 16
    job_id = "AJ_estimate_synthetic"
    request = ExportTraceServiceRequest()
    scope = request.resource_spans.add().scope_spans.add()
    scope.scope.name = "livekit-agents"
    root = scope.spans.add(
        name="agent_session", trace_id=bytes.fromhex(trace_id), span_id=b"\x01" * 8,
        start_time_unix_nano=ORIGIN, end_time_unix_nano=ORIGIN + 1,
    )
    root.attributes.add(key="job_id").value.string_value = job_id
    turn = scope.spans.add(
        name="agent_turn", trace_id=bytes.fromhex(trace_id), span_id=b"\x02" * 8, parent_span_id=b"\x01" * 8,
        start_time_unix_nano=ORIGIN + 2_000_000_000, end_time_unix_nano=ORIGIN + 3_000_000_000,
    )
    turn.attributes.add(key="lk.e2e_latency").value.double_value = 1.5
    with analysis_client(tmp_path) as client:
        initial = ready_catalog(client)
        assert client.post("/ingest/otlp/v1/traces", content=request.SerializeToString(),
                           headers=client.upload).status_code == 200
        timed = ready_catalog(client, lambda status: status["revision"] != initial["index"]["revision"])
        report = restarted_reply_report(ORIGIN // 1_000_000_000, job_id)
        assert client.post("/ingest/v1/livekit/session-report", headers=client.upload, files={
            "report": ("report.json", json.dumps(report), "application/json"),
        }).status_code == 202
        ready_catalog(client, lambda status: status["revision"] != timed["index"]["revision"])

        rows = query_api(client, "turns", sort={"field": "started_at", "direction": "asc"})["rows"]
        estimate = rows[1]["estimated_reply_latency_ms"]
        # The trace has no transcript text, so the estimate can't be paired with the turn: it keeps its own row.
        assert [(row["reply_latency_source"], row["reply_latency_ms"]) for row in rows] == [
            ("span", 1500), (None, None),
        ]
        assert rows[0]["estimated_reply_latency_ms"] is None and round(estimate) == 2500
        assert query_api(client, "turns", filters=TIMED)["total_count"] == 1
        estimated = query_api(client, "turns", filters=[{"field": "estimated_reply_latency_ms", "op": "not_null"}])
        assert estimated["total_count"] == 1


def test_startup_does_not_scan_old_archives_and_timestamps_remain_optional(tmp_path):
    original = saved_trace(tmp_path, "loose-file", span("agent_session", "root"))
    contents = original.read_bytes()
    untimed = span("agent_session", "root")
    del untimed["start_time_unix_nano"]

    with analysis_client(tmp_path) as client:
        assert client.get("/api/sessions").json()["total_count"] == 0
        assert upload_trace(client, "untimed", untimed).is_success
        status = ready_catalog(client)["index"]
        assert status["traces_without_start_time"] == 1
        assert status["spans_without_start_time"] == 1
        assert query_api(client, "calls")["total_count"] == 0
    with analysis_client(tmp_path) as client:
        assert client.get("/api/sessions/untimed/trace").status_code == 200
        assert original.read_bytes() == contents
