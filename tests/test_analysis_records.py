"""Analysis uses the same saved evidence as replay, from capture through query."""

import io
import json
import sqlite3
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from finchvox import analysis_index
from finchvox.adapters import LiveKitAdapter
from finchvox.analysis_records import build_analysis_records
from finchvox.metrics import Metrics
from finchvox.server import UnifiedServer

ORIGIN = 1_790_000_000_000_000_000
PREFIX = "/api/v1"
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

    assert records.session.service_name == "test-agent"
    assert records.session.service_version == "0.5.0"
    assert records.session.start_time == ORIGIN
    assert records.session.duration_ms == 1.000005
    assert records.session.measured_reply_count == replay.stats.count == 2
    assert records.session.max_reply_latency_ms == replay.stats.max_ms == 3520
    assert records.session.max_reply_span_id == "slow"
    assert records.session.tool_error_count == 1
    assert [row.reply_latency_ms for row in records.replies] == [0, 3520]
    assert records.replies[0].measured_at == ORIGIN + 1
    assert {row.source for row in records.replies} == {"span"}
    assert [row.name for row in records.spans if row.is_error] == ["function_tool"]
    assert "private arguments" not in repr(records)


def test_report_fallback_counts_without_inventing_a_saved_turn():
    spans = [
        span("agent_session", "root"),
        span("agent_turn", "unmeasured", 2, "root", [
            ("lk.e2e_latency", {"double_value": -1.0}),
        ]),
    ]
    records = build_analysis_records("demo-b", spans, report_reply(0))
    assert records.session.measured_reply_count == 1
    assert records.session.max_reply_latency_ms == 0
    assert records.session.max_reply_span_id is None
    assert records.replies[0].source == "livekit_session_report"
    assert records.replies[0].span_id is None
    assert records.replies[0].measured_at == ORIGIN + 2_000_000_000

    records = build_analysis_records("demo-b", spans, None)
    assert records.session.measured_reply_count == 0
    assert records.session.max_reply_latency_ms is None
    assert records.replies == []


@pytest.mark.parametrize("name", ["agent_turn", "turn"])
def test_report_measurement_can_cite_an_unambiguously_matched_reply_span(name):
    spans = [
        span("agent_session", "root"),
        span(name, "reply", 2, "root", [
            ("lk.pii.response.text", {"string_value": "Synthetic reply"}),
        ], service="voice-agent"),
    ]
    records = build_analysis_records("demo-c", spans, report_reply(1.5))
    assert records.replies[0].span_id == records.session.max_reply_span_id == "reply"
    assert records.replies[0].service_name is None


def test_missing_timestamp_and_unsupported_trace_are_distinct():
    turn = span("agent_turn", "reply", attributes=[("lk.e2e_latency", {"double_value": 2.0})])
    del turn["start_time_unix_nano"]
    records = build_analysis_records("untimed", [turn], None)
    assert records.session.start_time is None
    assert records.session.duration_ms is None
    assert records.session.measured_reply_count == 1
    assert records.replies[0].measured_at is None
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


def upload_trace(client, session_id, *spans):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as buffer:
        buffer.writestr(f"{session_id}/trace_{session_id}.jsonl",
                        "".join(f"{json.dumps(row)}\n" for row in spans))
    return client.post("/api/sessions/upload", files={"file": ("session.zip", archive.getvalue())})


def test_malformed_span_is_isolated_and_a_replacement_restores_evidence(tmp_path):
    saved_trace(tmp_path, "healthy", span("agent_session", "root"))
    saved_trace(tmp_path, "replaced", span("agent_session", "root"))
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        assert ready_catalog(client)
        assert query_api(client, "sessions")["total_count"] == 2
        assert upload_trace(client, "replaced", span("agent_session", "root"),
                            span(None, "bad")).status_code == 200
        ready_catalog(client, lambda status: status["unreadable_sessions"] == 1)
        assert [row["session_id"] for row in query_api(client, "sessions")["rows"]] == ["healthy"]
        assert upload_trace(client, "replaced", span("agent_session", "fixed")).status_code == 200
        ready_catalog(client, lambda status: status["unreadable_sessions"] == 0)
        assert query_api(client, "sessions")["total_count"] == 2


def test_report_notification_respects_case_rules_of_the_archive_filesystem(tmp_path):
    upper, lower = "AB" * 16, "ab" * 16
    turn = span("agent_turn", "reply", 1, "root", [
        ("lk.pii.response.text", {"string_value": "Synthetic reply"}),
    ])
    directory = saved_trace(tmp_path, upper, span("agent_session", "root"), turn).parent
    case_insensitive = directory.with_name(lower).exists()
    if not case_insensitive:
        saved_trace(tmp_path, lower, span("agent_session", "root"), turn)
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        initial = ready_catalog(client)["index"]["revision"]
        response = client.post(f"/collector/livekit/{lower}/report", json=report_reply(1.5))
        assert response.status_code == 201
        ready_catalog(client, lambda status: status["revision"] != initial)
        current = query_api(client, "sessions")
        assert current["total_count"] == (1 if case_insensitive else 2)
        [reply] = query_api(client, "replies")["rows"]
        assert reply["session_id"] == (upper if case_insensitive else lower)
        assert reply["trace_url"] == f"/sessions/{reply['session_id']}#trace?span=reply"
        assert query_api(client, "spans")["total_count"] == (2 if case_insensitive else 4)
        assert client.get(reply["trace_url"].split("#")[0]).status_code == 200
        assert client.delete(f"/api/sessions/{lower}").status_code == 204
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        assert query_api(client, "replies")["total_count"] == 0
        assert query_api(client, "sessions")["total_count"] == (0 if case_insensitive else 1)


def test_shutdown_joins_index_worker_without_publishing_its_old_snapshot(tmp_path, monkeypatch):
    saved_trace(tmp_path, "demo", span("agent_session", "original"))
    server = UnifiedServer(data_dir=tmp_path)
    started = Event()
    release = Event()
    original_build = analysis_index.build_analysis_records

    def delayed_build(session_id, spans, report):
        if spans[0]["span_id_hex"] == "old-refresh":
            started.set()
            assert release.wait(8)
        return original_build(session_id, spans, report)

    monkeypatch.setattr(analysis_index, "build_analysis_records", delayed_build)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stop_server = Event()

        def run_server():
            with TestClient(server.app) as client:
                ready_catalog(client)
                archived_spans = [
                    span("agent_session", "old-refresh"),
                    *(span("llm_request", f"step-{i}", i, "old-refresh") for i in range(3000)),
                ]
                assert upload_trace(client, "demo", *archived_spans).status_code == 200
                assert stop_server.wait(8)

        running = pool.submit(run_server)
        try:
            assert started.wait(8)
            stop_server.set()
            assert server.analysis._stop.wait(8)
            assert not running.done()
            saved_trace(tmp_path, "demo", span("agent_session", "replacement"))
        finally:
            stop_server.set()
            release.set()
        running.result(timeout=8)

    with sqlite3.connect(server.analysis.path) as db:
        assert db.execute("SELECT span_id FROM spans").fetchall() == [("original",)]
    with TestClient(server.app) as client:
        ready_catalog(client)
        assert query_api(client, "spans")["rows"][0]["span_id"] == "replacement"


def test_partial_session_does_not_borrow_labels_and_legacy_reply_can_cite_its_span():
    legacy_turn = span("turn", "reply", 2, attributes=[
        ("lk.e2e_latency", {"double_value": 1.5}),
    ], service="voice")
    tool = span("function_tool", "tool", 3, attributes=[
        ("lk.deployment_id", {"string_value": "another-deployment"}),
    ])
    records = build_analysis_records("partial", [legacy_turn, tool], None)
    assert records.session.service_name == "voice"
    assert records.session.deployment_id is None
    assert records.session.max_reply_span_id == "reply"
    assert records.replies[0].service_name == "voice"


def test_discover_search_count_compare_and_open_evidence(tmp_path):
    saved_trace(
        tmp_path, "demo-a",
        span("agent_session", "root", service="booking"),
        span("agent_turn", "reply", 10, "root", [("lk.e2e_latency", {"double_value": 3.52})],
             service="booking"),
        span("llm_request", "model", 11, "reply", [("lk.response.ttft", {"double_value": 3.2})]),
        span("function_tool", "failed", 12, "root", [("lk.function_tool.is_error", {"bool_value": True})]),
        span("function_tool", "retry", 13, "root"),
    )
    saved_trace(tmp_path, "demo-b", span("agent_session", "root", 2, service="support"),
                span("agent_turn", "reply", 14, "root", [("lk.e2e_latency", {"double_value": 0.0})],
                     service="support"))
    saved_trace(tmp_path, "demo-c", span("agent_session", "root", service="support"))
    saved_trace(tmp_path, "legacy-pipecat", span("conversation", "root"))

    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        catalog = ready_catalog(client)
        assert catalog["datasets"]["sessions"]["row_unit"] == "saved trace archive"
        assert catalog["datasets"]["replies"]["fields"]["reply_latency_ms"]["unit"] == "ms"
        assert len([route for route in client.get("/openapi.json").json()["paths"]
                    if route.startswith(PREFIX)]) == 4
        rows = query_api(client, "sessions", filters=[
            {"field": "max_reply_latency_ms", "op": "gt", "value": 3000},
        ])
        assert rows["total_count"] == 1
        assert rows["rows"][0]["max_reply_trace_url"] == "/sessions/demo-a#trace?span=reply"
        coverage = query_api(client, "sessions", mode="count", group_by=["reply_timing_source"])
        assert coverage["total_count"] == 3
        assert coverage["groups"] == [
            {"values": {"reply_timing_source": None}, "count": 1},
            {"values": {"reply_timing_source": "span"}, "count": 2},
        ]
        grouped = query_api(client, "replies", mode="count", group_by=["service_name", "service_version"])
        assert grouped["groups"] == [
            {"values": {"service_name": "booking", "service_version": "0.5.0"}, "count": 1},
            {"values": {"service_name": "support", "service_version": "0.5.0"}, "count": 1},
        ]
        support = query_api(client, "replies", filters=[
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
    saved_trace(tmp_path, "mixed", model, span("agent_session", "root", service="voice-agent",
                                             version="2.1"), turn, tool)

    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        ready_catalog(client)
        session = query_api(client, "sessions")["rows"][0]
        assert (session["service_name"], session["service_version"]) == ("voice-agent", "2.1")
        measurement = query_api(client, "replies")["rows"][0]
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


def test_query_window_is_exact_and_cursor_is_bound_to_query_and_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(analysis_index, "RECONCILE_SECONDS", 0.25)
    saved_trace(tmp_path, "older", span("agent_session", "one", 1))
    saved_trace(tmp_path, "newer", span("agent_session", "two", 2))
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        ready_catalog(client)
        first = query_api(client, "sessions", limit=1)
        second = query_api(client, "sessions", limit=1, cursor=first["next_cursor"])
        assert first["rows"][0]["session_id"] == "newer"
        assert second["rows"][0]["session_id"] == "older"
        assert first["total_count"] == second["total_count"] == 2
        exact = query_api(client, "sessions", **{
            "from": "2026-09-21T14:13:20.000000001Z",
            "to": "2026-09-21T14:13:20.000000002Z",
        })
        assert [row["session_id"] for row in exact["rows"]] == ["older"]
        wrong_query = client.post(f"{PREFIX}/query", json={
            "dataset": "sessions", **WINDOW, "limit": 2, "cursor": first["next_cursor"],
        })
        assert wrong_query.status_code == 400
        for field, value in [("tool_error_count", "0"), ("start_time); DROP TABLE spans", 0)]:
            response = client.post(f"{PREFIX}/query", json={
                "dataset": "sessions", **WINDOW, "filters": [{"field": field, "op": "eq", "value": value}],
            })
            assert response.status_code == 400
        saved_trace(tmp_path, "outside-notification", span("agent_session", "three", 3))
        ready_catalog(client, lambda status: status["revision"] != first["index"]["revision"])
        stale = client.post(f"{PREFIX}/query", json={
            "dataset": "sessions", **WINDOW, "limit": 1, "cursor": first["next_cursor"],
        })
        assert stale.status_code == 409
        assert query_api(client, "sessions", mode="count")["total_count"] == 3


def test_index_tracks_ingest_late_report_zip_replacement_and_deletion(tmp_path):
    session_id = "ab" * 16
    request = ExportTraceServiceRequest()
    resource = request.resource_spans.add()
    scope = resource.scope_spans.add()
    scope.scope.name = "livekit-agents"
    scope.spans.add(
        name="agent_session", trace_id=bytes.fromhex(session_id), span_id=b"\x01" * 8,
        start_time_unix_nano=ORIGIN, end_time_unix_nano=ORIGIN + 1,
    )
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        initial = ready_catalog(client)
        for _ in range(2):
            upload = client.post("/observability/traces/otlp/v0", content=request.SerializeToString())
            assert upload.status_code == 200
        ready_catalog(client, lambda status: status["revision"] != initial["index"]["revision"])
        current = query_api(client, "spans")
        assert current["total_count"] == 1
        report = client.post(f"/collector/livekit/{session_id}/report", json=report_reply(1.5))
        assert report.status_code == 201
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        current = query_api(client, "replies")
        assert current["rows"][0]["reply_latency_ms"] == 1500
        assert current["rows"][0]["trace_url"] is None

        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as buffer:
            buffer.writestr(f"{session_id}/trace_{session_id}.jsonl",
                            json.dumps(span("agent_session", "replacement")))
        assert client.post("/api/sessions/upload", files={"file": ("replacement.zip", archive.getvalue())}).status_code == 200
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        current = query_api(client, "spans")
        assert [row["span_id"] for row in current["rows"]] == ["replacement"]
        assert query_api(client, "replies")["total_count"] == 0
        assert client.delete(f"/api/sessions/{session_id}").status_code == 204
        ready_catalog(client, lambda status: status["revision"] != current["index"]["revision"])
        assert query_api(client, "sessions")["total_count"] == 0
        assert client.get(f"{PREFIX}/sessions/{session_id}/spans").status_code == 404


def test_startup_rebuild_and_coverage_keep_saved_evidence(tmp_path):
    original = saved_trace(tmp_path, "older", span("agent_session", "root"))
    (original.parent / "livekit_report.json").write_text("not JSON", encoding="utf-8")
    corrupt = saved_trace(tmp_path, "damaged")
    corrupt.write_text("not JSON\n", encoding="utf-8")
    untimed = span("agent_session", "root")
    del untimed["start_time_unix_nano"]
    saved_trace(tmp_path, "untimed", untimed)
    index_file = tmp_path / analysis_index.INDEX_FILENAME
    index_file.write_text("not SQLite", encoding="utf-8")

    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        status = ready_catalog(client)["index"]
        assert status["unreadable_sessions"] == status["sessions_without_start_time"] == 1
        assert status["unreadable_reports"] == 1
        assert status["spans_without_start_time"] == 1
        assert query_api(client, "sessions")["total_count"] == 1
        assert client.get("/api/sessions/older/trace").status_code == 200
    assert original.exists()
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        assert ready_catalog(client)["index"]["ready"]
        assert query_api(client, "sessions")["total_count"] == 1
        with sqlite3.connect(index_file) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (analysis_index.INDEX_VERSION,)
