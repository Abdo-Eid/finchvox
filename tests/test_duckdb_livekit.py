"""Synthetic LiveKit exports through the unified server's DuckDB store."""

import asyncio
import io
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import time
import wave
from contextlib import asynccontextmanager

import duckdb
import grpc
import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from livekit.protocol.metrics import MetricsRecordingHeader
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import LogsServiceStub
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import (
    TraceServiceStub,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

from finchvox.collector import livekit_recording
from finchvox.collector.otlp_records import log_record, span_record
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.livekit import upload_session_artifacts
from finchvox.server import UnifiedServer
from finchvox.session import Session
from tests import test_pipecat_session as saved_pipecat

START = 1796893200123456789
TRACE = b"\x11" * 16
ROOT = b"\x01" * 8
TURN = b"\x02" * 8
MODEL = b"\x03" * 8
JOB = "AJ_duckdb_trial"
SESSION = f"/api/sessions/{TRACE.hex()}"
WINDOW = {"from": "2026-12-10T09:00:00Z", "to": "2026-12-10T09:00:10Z"}


def traces(*, span_measurement=True):
    request = ExportTraceServiceRequest()
    spans = request.resource_spans.add().scope_spans.add().spans
    spans.add(
        trace_id=TRACE, span_id=ROOT, name="agent_session",
        start_time_unix_nano=START, end_time_unix_nano=START + 4_000_000_000,
        attributes=[KeyValue(key="job_id", value=AnyValue(string_value=JOB))],
    )
    spans.add(
        trace_id=TRACE, span_id=TURN, parent_span_id=ROOT, name="agent_turn",
        start_time_unix_nano=START + 1, end_time_unix_nano=START + 2_000_000_000,
        attributes=([KeyValue(key="lk.e2e_latency", value=AnyValue(double_value=1.5))] if span_measurement else []),
    )
    spans.add(
        trace_id=TRACE, span_id=MODEL, parent_span_id=TURN, name="llm_request",
        start_time_unix_nano=START + 2, end_time_unix_nano=START + 1_000_000_000,
    )
    return request.SerializeToString()


def logs():
    request = ExportLogsServiceRequest()
    records = request.resource_logs.add().scope_logs.add().log_records
    for _ in range(2):
        records.add(
            trace_id=TRACE, span_id=TURN, time_unix_nano=START + 1,
            body=AnyValue(string_value="Synthetic booking confirmed"),
        )
    return request.SerializeToString()


def recording():
    audio = io.BytesIO()
    with wave.open(audio, "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00\x00" * 8000)
    return audio.getvalue()


def report(job=JOB):
    return {
        "job_id": job, "room_id": "RM_test", "audio_recording_started_at": 1796893200.5,
        "chat_history": {"items": [{
            "type": "message", "role": "assistant", "content": ["Confirmed."],
            "created_at": 1796893201, "metrics": {"e2e_latency": 2.5},
        }]},
    }


def upload_recording(client, audio):
    summary = report()
    transcript = summary.pop("chat_history")
    header = MetricsRecordingHeader(job_id=JOB, room_id="RM_test", session_summary=json.dumps(summary))
    return client.post("/observability/recordings/v0", files={
        "header": ("header", header.SerializeToString()),
        "chat_history": ("chat.json", json.dumps(transcript)),
        "audio": ("recording.wav", audio, "audio/wav"),
    })


def send(client, signal, payload):
    response = client.post(f"/observability/{signal}/otlp/v0", content=payload)
    assert response.status_code == 200, response.text
    return response


def analysis(client, dataset, **options):
    return client.post("/api/v1/query", json={"dataset": dataset, **WINDOW, **options})


def wait_for_call(client):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        trace = client.get(f"{SESSION}/trace")
        result = analysis(client, "spans")
        if (trace.status_code == 200 and trace.json()["audio_start_time_unix_nano"] is not None
                and result.status_code == 200 and result.json()["total_count"] == 3):
            return
        time.sleep(0.02)
    pytest.fail("Recorded call did not become visible in both replay and analysis")


def evidence(client, session_id=None):
    session_id = session_id or TRACE.hex()
    session = f"/api/sessions/{session_id}"
    result = {}
    for path in ("trace", "conversation", "logs"):
        response = client.get(f"{session}/{path}")
        assert response.status_code == 200
        result[path] = response.json()
    for dataset in ("sessions", "replies", "spans"):
        response = analysis(client, dataset)
        assert response.status_code == 200, response.text
        payload = response.json()
        result[dataset] = (payload["total_count"], payload["rows"])
    detail = client.get(f"/api/v1/sessions/{session_id}/spans/{TURN.hex()}")
    assert detail.status_code == 200, detail.text
    result["turn"] = detail.json()["turn"]
    audio = client.get(f"{session}/audio", headers={"Range": "bytes=0-63"})
    assert audio.status_code == 206
    result["range"] = audio.content
    return result


def test_a_rejected_span_cannot_establish_a_livekit_job_match(tmp_path):
    original = ExportTraceServiceRequest.FromString(traces())
    original_spans = original.resource_spans[0].scope_spans[0].spans
    del original_spans[:2]
    conflict = ExportTraceServiceRequest.FromString(traces())
    conflicting_spans = conflict.resource_spans[0].scope_spans[0].spans
    del conflicting_spans[1:]
    conflicting_spans[0].span_id = MODEL

    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        send(client, "traces", original.SerializeToString())
        before = client.get(f"{SESSION}/raw").json()["traces"]
        assert [span["name"] for span in before] == ["llm_request"]
        response = send(client, "traces", conflict.SerializeToString())
        assert ExportTraceServiceResponse.FromString(response.content).partial_success.rejected_spans == 1
        assert client.get(f"{SESSION}/raw").json()["traces"] == before
        assert client.post("/collector/livekit/report", json=report()).status_code == 404

        send(client, "traces", traces())
        matched = client.post("/collector/livekit/report", json=report())
        assert matched.status_code == 201
        assert matched.json()["trace_id"] == TRACE.hex()


def test_early_python_audio_stays_private_until_its_trace_is_published(tmp_path):
    audio = recording()
    upload = f"/collector/livekit/{TRACE.hex()}"
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        assert client.post(f"{upload}/report", json=report()).status_code == 201
        assert client.post(f"{upload}/audio", files={"audio": ("call.wav", audio)}).status_code == 201
        assert client.get(f"{SESSION}/trace").status_code == 404
        assert client.get(f"{SESSION}/audio").status_code == 404
        assert not client.get(f"{SESSION}/audio/status").json()["finalized"]

    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        assert client.get(f"{SESSION}/audio").status_code == 404
        send(client, "traces", traces())
        assert client.get(f"{SESSION}/audio").content == audio
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == 1796893200500000000


def test_log_limit_uses_observed_time_when_event_time_is_missing(tmp_path):
    request = ExportLogsServiceRequest()
    records = request.resource_logs.add().scope_logs.add().log_records
    records.add(trace_id=TRACE, time_unix_nano=START + 1, body=AnyValue(string_value="earlier event"))
    records.add(trace_id=TRACE, observed_time_unix_nano=START + 2, body=AnyValue(string_value="later observation"))

    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        send(client, "traces", traces())
        send(client, "logs", request.SerializeToString())
        result = client.get(f"{SESSION}/logs", params={"limit": 1}).json()
        assert result["total_count"] == 2
        assert [log["body"]["string_value"] for log in result["logs"]] == ["earlier event"]


def test_duckdb_replays_the_same_call_after_retry_and_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(livekit_recording, "PENDING_CHECK_SECONDS", 0.02)
    audio = recording()
    candidate = tmp_path / "candidate"
    with TestClient(UnifiedServer(data_dir=candidate).app) as client:
        assert upload_recording(client, audio).status_code == 202
        assert client.get(f"{SESSION}/trace").status_code == 404
        send(client, "traces", traces())
        send(client, "logs", logs())
        wait_for_call(client)
        assert client.get(f"{SESSION}/audio").content == audio
        expected = evidence(client)

    assert not (candidate / "sessions").exists()
    with TestClient(UnifiedServer(data_dir=candidate).app) as client:
        assert upload_recording(client, audio).status_code == 202
        send(client, "traces", traces())
        send(client, "logs", logs())
        wait_for_call(client)
        assert evidence(client) == expected
        assert client.get(f"{SESSION}/audio").content == audio
        assert expected["logs"]["total_count"] == 2
        assert expected["trace"]["audio_start_time_unix_nano"] == 1796893200500000000
        assert expected["spans"][1][1]["trace_url"] == f"/sessions/{TRACE.hex()}#trace?span={TURN.hex()}"

        assert client.delete(SESSION).status_code == 204
        assert client.get(f"{SESSION}/audio").status_code == 404
        assert client.get(f"{SESSION}/trace").status_code == 404
        assert analysis(client, "spans").json()["total_count"] == 0
        assert upload_recording(client, audio).status_code == 400
        send(client, "traces", traces())
        assert client.get(f"{SESSION}/trace").status_code == 404
    assert not list((candidate / "recordings").rglob("*.wav"))


def _capture_until_killed(data_dir, stage, pipe):
    server = UnifiedServer(data_dir=data_dir, grpc_port=0)
    with pipe, TestClient(server.app) as client:
        if stage == "queued":
            assert upload_recording(client, recording()).status_code == 202
        elif stage == "hidden":
            def before_purge(call_id):
                pipe.send(stage)
                pipe.recv()

            server.capture.purge_deleted = before_purge
            client.delete(SESSION)
            return
        else:
            asyncio.run(server.start_grpc())
            with grpc.insecure_channel(f"127.0.0.1:{server.grpc_port}") as channel:
                assert not TraceServiceStub(channel).Export(
                    ExportTraceServiceRequest.FromString(traces()), timeout=5,
                ).HasField("partial_success")
                assert not LogsServiceStub(channel).Export(
                    ExportLogsServiceRequest.FromString(logs()), timeout=5,
                ).HasField("partial_success")
            wait_for_call(client)
        pipe.send(stage)
        pipe.recv()


def _kill_at(data_dir, stage):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_capture_until_killed, args=(data_dir, stage, child))
    process.start()
    with parent, child:
        try:
            assert parent.poll(25), f"Child did not reach {stage}"
            assert parent.recv() == stage
        finally:
            if process.is_alive():
                process.kill()
            process.join(10)
            assert not process.is_alive()
            process.close()


def test_duckdb_http_capture_survives_process_kills_and_isolated_restore(tmp_path):
    source = tmp_path / "capture"
    _kill_at(source, "queued")
    _kill_at(source, "committed")
    with TestClient(UnifiedServer(data_dir=source).app) as client:
        wait_for_call(client)
        expected = evidence(client)
        assert expected["logs"]["total_count"] == 2
        assert client.get(f"{SESSION}/audio").content == recording()
        send(client, "traces", traces())
        send(client, "logs", logs())
        assert evidence(client) == expected

    with duckdb.connect(source / "evidence.duckdb") as connection:
        connection.execute("CHECKPOINT")
    restored = tmp_path / "restored"
    shutil.copytree(source / "recordings", restored / "recordings")
    shutil.copyfile(source / "evidence.duckdb", restored / "evidence.duckdb")
    source.rename(tmp_path / "capture-offline")
    with TestClient(UnifiedServer(data_dir=restored).app) as client:
        assert evidence(client) == expected
        assert client.get(f"{SESSION}/audio").content == recording()


def test_restore_before_deletion_applies_later_ledger_before_serving(tmp_path):
    source = tmp_path / "live"
    with TestClient(UnifiedServer(data_dir=source).app) as client:
        assert upload_recording(client, recording()).status_code == 202
        send(client, "traces", traces())
        send(client, "logs", logs())
        wait_for_call(client)
        related_id = b"\x22" * 16
        request = ExportTraceServiceRequest()
        request.resource_spans.add().scope_spans.add().spans.add(
            trace_id=related_id, span_id=ROOT, name="job_shutdown",
            start_time_unix_nano=START, end_time_unix_nano=START + 2,
            attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=JOB))],
        )
        send(client, "traces", request.SerializeToString())
        other_trace = b"\x33" * 16
        request = ExportTraceServiceRequest.FromString(traces())
        for span in request.resource_spans[0].scope_spans[0].spans:
            span.trace_id = other_trace
            if span.name == "agent_session":
                span.attributes[0].value.string_value = "AJ_other"
        send(client, "traces", request.SerializeToString())
        assert (client.post(f"/collector/livekit/{other_trace.hex()}/audio", files={
            "audio": ("other.wav", recording()),
        })).status_code == 201

    restored = tmp_path / "restored"
    shutil.copytree(source / "recordings", restored / "recordings")
    shutil.copyfile(source / "evidence.duckdb", restored / "evidence.duckdb")
    _kill_at(source, "hidden")
    assert list((source / "recordings" / TRACE.hex()).iterdir())
    with TestClient(UnifiedServer(data_dir=source).app) as client:
        assert client.get(f"{SESSION}/audio").status_code == 404
        assert not (source / "recordings" / TRACE.hex()).exists()

    ledger = tmp_path / "later-deletions.json"
    capture = DuckDBCapture(source)
    try:
        capture.write_deletion_ledger(ledger)
    finally:
        capture.close()
    source.rename(tmp_path / "live-offline")
    capture = DuckDBCapture(restored)
    try:
        capture.apply_deletion_ledger(ledger)
        capture.apply_deletion_ledger(ledger)
    finally:
        capture.close()
    with TestClient(UnifiedServer(data_dir=restored).app) as client:
        for removed in (TRACE, related_id):
            assert client.get(f"/api/sessions/{removed.hex()}/trace").status_code == 404
            assert not (restored / "recordings" / removed.hex()).exists()
        assert client.get(f"{SESSION}/audio").status_code == 404
        assert client.get(f"/api/sessions/{other_trace.hex()}/audio").content == recording()
        rows = analysis(client, "spans").json()["rows"]
        assert len(rows) == 3
        assert all(row["session_id"] == other_trace.hex() for row in rows)
        assert upload_recording(client, recording()).status_code == 400
        send(client, "traces", traces())
        send(client, "logs", logs())
        assert client.get(f"{SESSION}/trace").status_code == 404


def test_recording_replacement_preserves_previous_bytes_and_timing_until_commit(tmp_path, monkeypatch):
    server = UnifiedServer(data_dir=tmp_path)
    old_audio = recording()
    new_audio = old_audio[:-2] + b"\x01\x00"
    route = f"/collector/livekit/{TRACE.hex()}/audio"
    with TestClient(server.app, raise_server_exceptions=False) as client:
        send(client, "traces", traces())
        summary = report()
        assert client.post("/collector/livekit/report", json=summary).status_code == 201
        assert client.post(route, files={"audio": ("call.wav", old_audio)}).status_code == 201
        replacement_start = 1796893200750000123
        summary["audio_recording_started_at"] = replacement_start
        assert client.post("/collector/livekit/report", json=summary).status_code == 201

        def fail_copy(*args):
            raise OSError("simulated recording copy failure")

        with monkeypatch.context() as patch:
            patch.setattr(server.capture, "_write_artifact", fail_copy)
            assert client.post(route, files={"audio": ("call.wav", new_audio)}).status_code == 500
        assert client.get(f"{SESSION}/audio").content == old_audio
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == 1796893200500000000
        assert client.post(route, files={"audio": ("call.wav", new_audio)}).status_code == 201
        assert client.post(route, files={"audio": ("call.wav", old_audio)}).status_code == 201
        assert client.get(f"{SESSION}/audio").content == new_audio
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == replacement_start

    recordings = tmp_path / "recordings" / TRACE.hex()
    assert len(list(recordings.iterdir())) == 2
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        assert [path.read_bytes() for path in recordings.iterdir()] == [new_audio]
        assert client.get(f"{SESSION}/audio").content == new_audio


def test_session_zips_round_trip_on_a_fresh_server(tmp_path):
    original = tmp_path / "sources" / "archive-booking"
    original.mkdir(parents=True)
    alias = original.name
    traces_request = ExportTraceServiceRequest.FromString(traces())
    resource = traces_request.resource_spans[0]
    scope = resource.scope_spans[0]
    (original / f"trace_{alias}.jsonl").write_text(
        "".join(f"{json.dumps(span_record(span, resource, scope))}\n" for span in scope.spans),
        encoding="utf-8",
    )
    log_request = ExportLogsServiceRequest.FromString(logs())
    resource = log_request.resource_logs[0]
    scope = resource.scope_logs[0]
    (original / f"logs_{alias}.jsonl").write_text(
        "".join(f"{json.dumps(log_record(log, resource, scope))}\n" for log in scope.log_records),
        encoding="utf-8",
    )
    (original / f"environment_{alias}.json").write_text('{"sdk":"synthetic"}', encoding="utf-8")
    (original / "livekit_report.json").write_text(json.dumps(report()), encoding="utf-8")
    (original / "audio.wav").write_bytes(recording())
    pipecat = original.parent / saved_pipecat.SESSION_ID
    chunks = pipecat / "audio"
    chunks.mkdir(parents=True)
    for filename, rows in (("trace", saved_pipecat.SPANS), ("logs", saved_pipecat.LOGS)):
        (pipecat / f"{filename}_{saved_pipecat.SESSION_ID}.jsonl").write_text(
            "".join(f"{json.dumps(row)}\n" for row in rows), encoding="utf-8",
        )
    for number in range(2):
        saved_pipecat.write_wav_chunk(chunks / f"chunk_{number:04}.wav")

    backup_view = f"/api/sessions/{alias}"
    pipecat_view = f"/api/sessions/{saved_pipecat.SESSION_ID}"
    sources = {}
    for folder in (original, pipecat):
        with Session(folder).to_zip() as archive:
            sources[folder.name] = archive.read()
    original.parent.rename(tmp_path / "sources-offline")
    with TestClient(UnifiedServer(data_dir=tmp_path / "first").app) as client:
        for session_id in (alias, saved_pipecat.SESSION_ID, alias):
            response = client.post("/api/sessions/upload", files={"file": ("session.zip", sources[session_id])})
            assert response.status_code == 200, response.text
        expected = evidence(client, alias)
        pipecat_audio = client.get(f"{pipecat_view}/audio").content
        pipecat_expected = {kind: client.get(f"{pipecat_view}/{kind}").json()
                            for kind in ("conversation", "logs", "trace")}
        assert client.get(f"{backup_view}/audio").content == recording()
        assert client.get(f"{backup_view}/environment").json() == {"sdk": "synthetic"}
        assert f"/sessions/{alias}#trace?span={TURN.hex()}" in json.dumps(expected["spans"])
        downloads = {path: client.get(f"{path}/download").content for path in (backup_view, pipecat_view)}

    with TestClient(UnifiedServer(data_dir=tmp_path / "round-trip").app) as client:
        for path, archive_bytes in downloads.items():
            response = client.post("/api/sessions/upload", files={"file": ("session.zip", archive_bytes)})
            assert response.status_code == 200, response.text
            assert response.json()["session_id"] == path.split("/")[-1]
        assert evidence(client, alias) == expected
        assert client.get(f"{pipecat_view}/audio").content == pipecat_audio
        for kind, content in pipecat_expected.items():
            assert client.get(f"{pipecat_view}/{kind}").json() == content
        assert client.delete(backup_view).status_code == 204
        response = client.post("/api/sessions/upload", files={"file": ("session.zip", downloads[backup_view])})
        assert response.status_code == 400


def test_early_related_trace_and_report_measurement_are_published_with_the_call(tmp_path):
    related_id = b"\x22" * 16
    related_path = f"/api/sessions/{related_id.hex()}/trace"
    request = ExportTraceServiceRequest()
    request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=related_id, span_id=ROOT, name="job_shutdown",
        start_time_unix_nano=START, end_time_unix_nano=START + 2,
        attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=JOB))],
    )
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        send(client, "traces", request.SerializeToString())
        assert client.get(related_path).status_code == 404
        assert upload_recording(client, recording()).status_code == 202
        send(client, "traces", traces(span_measurement=False))
        assert client.get(related_path).status_code == 200
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            rows = analysis(client, "replies").json()["rows"]
            if rows:
                break
            time.sleep(0.02)
        assert len(rows) == 1
        assert rows[0]["source"] == "livekit_session_report"
        assert rows[0]["reply_latency_ms"] == 2500
        assert client.delete(SESSION).status_code == 204
        assert client.get(related_path).status_code == 404
        assert analysis(client, "replies").json()["total_count"] == 0


@asynccontextmanager
async def serve(server):
    """Use real loopback HTTP and gRPC with ephemeral ports."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        http = uvicorn.Server(uvicorn.Config(server.app, log_level="warning", access_log=False))
        await server.start_grpc()
        task = asyncio.create_task(http.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not http.started:
                    if task.done():
                        await task
                        pytest.fail("Finchvox exited before starting HTTP")
                    await asyncio.sleep(0.01)
            yield url
        finally:
            http.should_exit = True
            try:
                await asyncio.wait_for(task, 10)
            finally:
                await asyncio.to_thread(server.grpc_server.stop(0).wait)


@pytest.mark.asyncio
async def test_python_grpc_and_http_use_the_same_catalog_and_replay_as_redirected_http(tmp_path, monkeypatch):
    pytest.importorskip("livekit.agents")
    monkeypatch.setattr(livekit_recording, "PENDING_CHECK_SECONDS", 0.02)
    audio = tmp_path / "call.wav"
    audio.write_bytes(recording())
    for mode in ("redirected", "python"):
        server = UnifiedServer(data_dir=tmp_path / mode, grpc_port=0)
        async with serve(server) as url, httpx2.AsyncClient(base_url=url) as client:
            with grpc.insecure_channel(f"127.0.0.1:{server.grpc_port}") as channel:
                trace_client, log_client = TraceServiceStub(channel), LogsServiceStub(channel)
                request = ExportTraceServiceRequest.FromString(traces())
                if mode == "redirected":
                    assert (await client.post("/observability/traces/otlp/v0", content=traces())).content == b""
                    assert (await client.post("/observability/logs/otlp/v0", content=logs())).content == b""
                    def upload_redirected_audio():
                        with httpx2.Client(base_url=url) as sync_client:
                            assert upload_recording(sync_client, recording()).status_code == 202

                    await asyncio.to_thread(upload_redirected_audio)
                else:
                    assert not trace_client.Export(request, timeout=5).HasField("partial_success")
                    assert not log_client.Export(ExportLogsServiceRequest.FromString(logs()), timeout=5).HasField(
                        "partial_success",
                    )
                    assert await upload_session_artifacts(report=report(), audio_path=audio, endpoint=url) == TRACE.hex()
                assert (await client.post(f"/collector/environment/{TRACE.hex()}", json={"runtime": "test"})).is_success
                assert (await client.get(f"{SESSION}/environment")).json() == {"runtime": "test"}
                async with asyncio.timeout(8):
                    while (await client.get(f"{SESSION}/audio")).status_code == 404:
                        await asyncio.sleep(0.02)

                def read_evidence():
                    with httpx2.Client(base_url=url) as sync_client:
                        return evidence(sync_client)

                observed = await asyncio.to_thread(read_evidence)
                if mode == "redirected":
                    expected = observed
                    continue
                assert observed == expected
                assert await upload_session_artifacts(report=report(), audio_path=audio, endpoint=url) == TRACE.hex()
                assert not trace_client.Export(request, timeout=5).HasField("partial_success")
                assert not log_client.Export(ExportLogsServiceRequest.FromString(logs()), timeout=5).HasField(
                    "partial_success",
                )
                assert await asyncio.to_thread(read_evidence) == expected

                # LiveKit may send a job-only log or a redirected recording before the gRPC anchor.
                other_trace = b"\x33" * 16
                other_job = "AJ_same_room"
                early = ExportLogsServiceRequest()
                early.resource_logs.add().scope_logs.add().log_records.add(
                    time_unix_nano=START, body=AnyValue(string_value="Second job only"),
                    attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=other_job))],
                )
                assert not log_client.Export(early, timeout=5).HasField("partial_success")
                header = MetricsRecordingHeader(job_id=other_job, session_summary=json.dumps(report(other_job)))
                other_audio = recording()[:-2] + b"\x01\x00"
                response = await client.post("/observability/recordings/v0", files={
                    "header": ("header", header.SerializeToString()),
                    "audio": ("other.wav", other_audio),
                })
                assert response.status_code == 202
                other = f"/api/sessions/{other_trace.hex()}"
                assert (await client.get(f"{other}/audio")).status_code == 404
                for span in request.resource_spans[0].scope_spans[0].spans:
                    span.trace_id = other_trace
                    if span.name == "agent_session":
                        span.attributes[0].value.string_value = other_job
                assert not trace_client.Export(request, timeout=5).HasField("partial_success")
                async with asyncio.timeout(8):
                    while (stored := await client.get(f"{other}/audio")).status_code == 404:
                        await asyncio.sleep(0.02)
                assert stored.content == other_audio
                assert (await client.get(f"{other}/logs")).json()["total_count"] == 1
                assert (await client.get(f"{SESSION}/audio")).content == recording()
                assert (await client.delete(SESSION)).status_code == 204
                assert (await client.post(f"/collector/livekit/{TRACE.hex()}/report", json=report())).status_code == 404
                assert (await client.get(f"{other}/audio")).content == other_audio

                # Use Finchvox's real Python SDK configuration and exporters in an isolated process.
                sdk = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-c", """
import asyncio, logging, sys
from finchvox import flush_livekit, init_livekit
from finchvox.livekit import upload_session_artifacts
provider = init_livekit(endpoint=sys.argv[1], http_endpoint=sys.argv[2])
with provider.get_tracer("synthetic").start_as_current_span("agent_session", attributes={"job_id": "AJ_sdk"}):
    logging.getLogger("synthetic").warning("Python SDK log")
assert flush_livekit(provider)
trace_id = asyncio.run(upload_session_artifacts(
    report={"job_id": "AJ_sdk", "room_id": "RM_test", "audio_recording_started_at": 1796893200.5},
    audio_path=sys.argv[3], endpoint=sys.argv[2],
))
print(trace_id)
""", f"http://127.0.0.1:{server.grpc_port}", url, str(audio)],
                    env={key: value for key, value in os.environ.items() if key != "LIVEKIT_OBSERVABILITY_URL"},
                    capture_output=True, text=True, timeout=30, check=False,
                )
                assert sdk.returncode == 0, sdk.stderr
                sdk_session = f"/api/sessions/{sdk.stdout.strip()}"
                assert (await client.get(f"{sdk_session}/audio")).content == recording()
                assert "Python SDK log" in (await client.get(f"{sdk_session}/logs")).text


@pytest.mark.asyncio
async def test_duckdb_accepts_the_installed_livekit_sdks_redirected_uploads(tmp_path):
    pytest.importorskip("livekit.agents")
    from tests.test_livekit_observability_url import upload_with_livekit_sdk

    audio_path = tmp_path / "call.wav"
    audio_path.write_bytes(recording())
    server = UnifiedServer(data_dir=tmp_path / "capture", grpc_port=0)
    async with serve(server) as url, httpx2.AsyncClient(base_url=url) as client:
        await asyncio.to_thread(upload_with_livekit_sdk, url, audio_path)
        [session] = (await client.get("/api/sessions")).json()["sessions"]
        path = f"/api/sessions/{session['session_id']}"
        async with asyncio.timeout(8):
            while (audio := await client.get(f"{path}/audio")).status_code == 404:
                await asyncio.sleep(0.02)
        assert audio.content == recording()
        assert "مرحبا" in (await client.get(f"{path}/conversation")).text
        log_results = (await client.get(f"{path}/logs")).text
        assert "hello from the agent" in log_results
        assert "outside an active span" in log_results
