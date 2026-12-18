"""Synthetic LiveKit exports through the unified server's DuckDB store."""

import asyncio
import io
import json
import multiprocessing
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from threading import Event
from zipfile import ZipFile

import duckdb
import pytest
import uvicorn
from livekit.protocol.metrics import MetricsRecordingHeader
from loguru import logger
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

from finchvox import duckdb_analysis, duckdb_capture
from finchvox.call_catalog import deployment_storage_id
from finchvox.collector import ingest_routes
from finchvox.collector.otlp_records import log_record, span_record
from finchvox.config import FinchvoxConfig, MaintenanceSettings, ServerSettings
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.livekit import upload_session_artifacts
from finchvox.recording_store import (
    BINDING_FILE,
    OWNER_KEY,
    RecordingStoreMismatch,
    recording_namespace,
)
from finchvox.server import UnifiedServer
from finchvox.session import Session
from finchvox.shared_accounts import SharedAccounts
from tests import test_pipecat_session as saved_pipecat
from tests.auth_helpers import (
    async_http_client,
    audio_url,
    client_for,
    http_client,
    livekit_url,
    upload_token,
)

START = 1796893200123456789
TRACE = b"\x11" * 16
ROOT = b"\x01" * 8
TURN = b"\x02" * 8
MODEL = b"\x03" * 8
# Span IDs in a separate trace of the same call. The SDK's IDs are random, so they never repeat the call's.
SHUTDOWN = b"\x04" * 8
LATE = b"\x05" * 8
JOB = "AJ_duckdb_trial"
# Every upload below comes from the default test credential, so calls are stored
# under this deployment and their IDs are namespaced by it.
DEPLOYMENT = "upload:test-worker"
PROTOBUF = {"Content-Type": "application/x-protobuf"}


def stored(trace_id: str) -> str:
    """The session ID Finchvox shows for a trace ID the agent sent."""
    return deployment_storage_id(DEPLOYMENT, trace_id)


def namespace(trace_id: str) -> str:
    """The recording store folder for a trace ID the agent sent."""
    return recording_namespace(stored(trace_id))


SESSION_ID = stored(TRACE.hex())
SESSION = f"/api/sessions/{SESSION_ID}"
RECORDING_ROUTE = f"/ingest/v1/calls/{TRACE.hex()}/recording"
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
    return client.post("/ingest/livekit/observability/recordings/v0", files={
        "header": ("header", header.SerializeToString()),
        "chat_history": ("chat.json", json.dumps(transcript)),
        "audio": ("recording.wav", audio, "audio/wav"),
    }, headers=client.upload)


def upload_report(client, summary, audio=None):
    """The Python integration's session-end upload: the report, then optionally the recording."""
    files = {"report": ("report.json", json.dumps(summary), "application/json")}
    if audio is not None:
        files["audio"] = ("call.wav", audio, "audio/wav")
    return client.post("/ingest/v1/livekit/session-report", files=files, headers=client.upload)


def put_recording(client, audio, trace_id=None, filename="call.wav"):
    trace_id = trace_id or TRACE.hex()
    return client.put(
        f"/ingest/v1/calls/{trace_id}/recording", files={"audio": (filename, audio)},
    )


def send(client, signal, payload):
    """Upload the way LIVEKIT_OBSERVABILITY_URL sends it."""
    response = client.post(
        f"/ingest/livekit/observability/{signal}/otlp/v0", content=payload, headers=client.upload,
    )
    assert response.status_code == 200, response.text
    return response


def send_otlp(client, signal, payload):
    """Upload to the standard OTLP/HTTP endpoint any exporter can use."""
    response = client.post(f"/ingest/otlp/v1/{signal}", content=payload, headers={**client.upload, **PROTOBUF})
    assert response.status_code == 200, response.text
    return response


def wait_for_report(client, session_id=SESSION_ID, *, start=None):
    """A session report is attached in the background once its job's traces are stored."""
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        response = client.get(f"/api/sessions/{session_id}/raw")
        saved = response.json().get("livekit_session_report") if response.status_code == 200 else None
        if saved is not None and (start is None or saved.get("audio_recording_started_at") == start):
            return saved
        time.sleep(0.02)
    pytest.fail("Session report was not attached")


def wait_for_audio(client, session_id=SESSION_ID):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/sessions/{session_id}/audio")
        if response.status_code == 200:
            return response.content
        time.sleep(0.02)
    pytest.fail("Recording was not attached")


TIMED = [{"field": "reply_latency_ms", "op": "not_null"}]


def analysis(client, dataset, **options):
    return client.post(
        "/api/v1/query", json={"dataset": dataset, **WINDOW, **options}, headers=client.timing,
    )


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
    session_id = session_id or SESSION_ID
    session = f"/api/sessions/{session_id}"
    result = {}
    for path in ("trace", "conversation", "logs"):
        response = client.get(f"{session}/{path}")
        assert response.status_code == 200
        result[path] = response.json()
    for dataset in ("calls", "turns", "spans"):
        response = analysis(client, dataset)
        assert response.status_code == 200, response.text
        payload = response.json()
        result[dataset] = (payload["total_count"], payload["rows"])
    detail = client.get(
        f"/api/v1/sessions/{session_id}/spans/{TURN.hex()}", headers=client.timing,
    )
    assert detail.status_code == 200, detail.text
    result["turn"] = detail.json()["turn"]
    audio = client.get(audio_url(session), headers={"Range": "bytes=0-63"})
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

    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server) as client:
        send(client, "traces", original.SerializeToString())
        before = client.get(f"{SESSION}/raw").json()["traces"]
        assert [span["name"] for span in before] == ["llm_request"]
        response = send(client, "traces", conflict.SerializeToString())
        assert ExportTraceServiceResponse.FromString(response.content).partial_success.rejected_spans == 1
        assert client.get(f"{SESSION}/raw").json()["traces"] == before
        # The report is queued, but the rejected span gave its job no call to attach to.
        assert upload_report(client, report()).status_code == 202
        assert server.capture.resolve_recording(report(), DEPLOYMENT) is None
        assert "livekit_session_report" not in client.get(f"{SESSION}/raw").json()

        send(client, "traces", traces())
        assert server.capture.resolve_recording(report(), DEPLOYMENT) == SESSION_ID
        assert wait_for_report(client)["job_id"] == JOB


def test_early_python_audio_stays_private_until_its_trace_is_published(tmp_path):
    audio = recording()
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        assert upload_report(client, report(), audio).status_code == 202
        assert client.get(f"{SESSION}/trace").status_code == 404
        assert client.get(audio_url(SESSION)).status_code == 404
        assert not client.get(f"{SESSION}/audio/status").json()["finalized"]

    # The queued upload survives a restart and attaches once the trace arrives.
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        assert client.get(audio_url(SESSION)).status_code == 404
        send(client, "traces", traces())
        assert wait_for_audio(client) == audio
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == 1796893200500000000


@pytest.mark.parametrize("how", ["project setting", "session option", "not asked"])
def test_a_job_that_asked_for_pii_redaction_is_stored_with_a_warning(tmp_path, how):
    """LiveKit leaves masking to the server that stores the upload; Finchvox doesn't mask, so it says so."""
    messages = []
    sink = logger.add(lambda message: messages.append(message.record["message"]), level="WARNING")
    try:
        with client_for(UnifiedServer(data_dir=tmp_path)) as client:
            if how == "project setting":
                # LiveKit's own upload carries the project setting in its header.
                summary = report()
                transcript = summary.pop("chat_history")
                header = MetricsRecordingHeader(
                    job_id=JOB, room_id="RM_test", session_summary=json.dumps(summary), redaction_enabled=True,
                )
                response = client.post("/ingest/livekit/observability/recordings/v0", files={
                    "header": ("header", header.SerializeToString()),
                    "chat_history": ("chat.json", json.dumps(transcript)),
                }, headers=client.upload)
            else:
                # The Python integration sends the report, whose options hold record={"redaction": ...}.
                options = {"recording_options": {"redaction": how == "session option"}}
                response = upload_report(client, {**report(), "options": options})
            assert response.status_code == 202
            send(client, "traces", traces())
            # Stored as received: the warning is the only difference.
            assert wait_for_report(client)["chat_history"]["items"][0]["content"] == ["Confirmed."]
    finally:
        logger.remove(sink)
    warned = [message for message in messages if "asked for PII redaction" in message]
    assert len(warned) == (0 if how == "not asked" else 1)
    assert not warned or 'record={"transcript": False, "audio": False}' in warned[0]


def test_log_limit_uses_observed_time_when_event_time_is_missing(tmp_path):
    request = ExportLogsServiceRequest()
    records = request.resource_logs.add().scope_logs.add().log_records
    records.add(trace_id=TRACE, time_unix_nano=START + 1, body=AnyValue(string_value="earlier event"))
    records.add(trace_id=TRACE, observed_time_unix_nano=START + 2, body=AnyValue(string_value="later observation"))

    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        send(client, "traces", traces())
        send(client, "logs", request.SerializeToString())
        result = client.get(f"{SESSION}/logs", params={"limit": 1}).json()
        assert result["total_count"] == 2
        assert [log["body"]["string_value"] for log in result["logs"]] == ["earlier event"]


def test_duckdb_replays_the_same_call_after_retry_and_restart(tmp_path):
    audio = recording()
    candidate = tmp_path / "candidate"
    with client_for(UnifiedServer(data_dir=candidate)) as client:
        assert upload_recording(client, audio).status_code == 202
        assert client.get(f"{SESSION}/trace").status_code == 404
        send(client, "traces", traces())
        send(client, "logs", logs())
        wait_for_call(client)
        assert client.get(audio_url(SESSION)).content == audio
        expected = evidence(client)

    assert not (candidate / "sessions").exists()
    with client_for(UnifiedServer(data_dir=candidate)) as client:
        assert upload_recording(client, audio).status_code == 202
        send(client, "traces", traces())
        send(client, "logs", logs())
        wait_for_call(client)
        assert evidence(client) == expected
        assert client.get(audio_url(SESSION)).content == audio
        assert expected["logs"]["total_count"] == 2
        assert expected["trace"]["audio_start_time_unix_nano"] == 1796893200500000000
        assert expected["spans"][1][1]["trace_url"] == f"/sessions/{SESSION_ID}#trace?span={TURN.hex()}"

        assert client.delete(SESSION).status_code == 204
        assert client.get(audio_url(SESSION)).status_code == 404
        assert client.get(f"{SESSION}/trace").status_code == 404
        assert analysis(client, "spans").json()["total_count"] == 0
        assert upload_recording(client, audio).status_code == 400
        send(client, "traces", traces())
        assert client.get(f"{SESSION}/trace").status_code == 404
    assert not list((candidate / "recordings").rglob("*.wav"))


def _capture_until_killed(data_dir, stage, pipe, s3=None):
    if s3:
        from finchvox.recording_store import RecordingStore

        server = UnifiedServer(data_dir=data_dir, store=RecordingStore.s3(**s3))
    else:
        server = UnifiedServer(data_dir=data_dir)
    with pipe, client_for(server) as client:
        def reached():
            pipe.send(stage)
            pipe.recv()

        if stage in {"journaled", "stored", "settled", "published"}:
            send(client, "traces", traces())
            put = server.capture.store.put
            stage_recording = server.capture._stage_recording

            def pause_put(*args):
                if stage == "journaled":
                    reached()
                put(*args)
                reached()

            def pause_publication(*args, **kwargs):
                staged = stage_recording(*args, **kwargs)
                reached()
                return staged

            if stage in {"journaled", "stored"}:
                server.capture.store.put = pause_put
            elif stage == "settled":
                server.capture._stage_recording = pause_publication
            else:
                # Pause the route after the reference commits but before its HTTP response.
                # The route holds the capture's method, so pause where it leaves staging.
                stage_upload = ingest_routes.stage_final_recording

                @asynccontextmanager
                async def pause_reply(*args, **kwargs):
                    async with stage_upload(*args, **kwargs) as staged:
                        yield staged
                    reached()

                ingest_routes.stage_final_recording = pause_reply
            assert put_recording(client, recording()).status_code == 204
            return
        if stage == "queued":
            assert upload_recording(client, recording()).status_code == 202
        elif stage == "hidden":
            def before_purge(call_id=None):
                pipe.send(stage)
                pipe.recv()

            server.capture.purge_deleted = before_purge
            client.delete(SESSION)
            return
        else:
            assert not ExportTraceServiceResponse.FromString(
                send_otlp(client, "traces", traces()).content,
            ).HasField("partial_success")
            assert not ExportLogsServiceResponse.FromString(
                send_otlp(client, "logs", logs()).content,
            ).HasField("partial_success")
            wait_for_call(client)
        pipe.send(stage)
        pipe.recv()


def _kill_at(data_dir, stage, s3=None):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_capture_until_killed, args=(data_dir, stage, child, s3))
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
    with client_for(UnifiedServer(data_dir=source)) as client:
        wait_for_call(client)
        expected = evidence(client)
        assert expected["logs"]["total_count"] == 2
        assert client.get(audio_url(SESSION)).content == recording()
        send(client, "traces", traces())
        send(client, "logs", logs())
        assert evidence(client) == expected

    with duckdb.connect(source / "finchvox.duckdb") as connection:
        connection.execute("CHECKPOINT")
    restored = tmp_path / "restored"
    shutil.copytree(source / "recordings", restored / "recordings")
    shutil.copyfile(source / "finchvox.duckdb", restored / "finchvox.duckdb")
    shutil.copyfile(source / "recording-store.json", restored / "recording-store.json")
    source.rename(tmp_path / "capture-offline")
    with client_for(UnifiedServer(data_dir=restored)) as client:
        assert evidence(client) == expected
        assert client.get(audio_url(SESSION)).content == recording()


def _run_shutdown_probe(data_dir, pipe, blocked):
    config = FinchvoxConfig(
        server=ServerSettings(data_dir=data_dir, shutdown_grace_seconds=1),
        maintenance=MaintenanceSettings(recording_reconcile_interval_seconds=1),
    )
    server = UnifiedServer(config=config, port=0)
    reconcile = server.capture.reconcile_recordings
    startup = True

    def reconcile_on_timer():
        nonlocal startup
        if startup:
            startup = False
            reconcile()
            return
        scratch = data_dir / "probe.wav"
        audio = recording()
        for version in (audio, audio[:-2] + b"\x01\x00"):
            scratch.write_bytes(version)
            server.capture.store_recording(TRACE.hex(), scratch)
        delete = server.capture.store.delete

        def delete_during_shutdown(key):
            pipe.send(key)
            signal.raise_signal(signal.SIGINT)
            if blocked:
                Event().wait()
            delete(key)

        server.capture.store.delete = delete_during_shutdown
        reconcile()

    with pipe:
        server.capture.reconcile_recordings = reconcile_on_timer
        server.run()


@pytest.mark.parametrize("blocked", [False, True])
def test_cli_shutdown_deadline_preserves_interrupted_recording_cleanup(tmp_path, blocked):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_run_shutdown_probe, args=(tmp_path, child, blocked))
    process.start()
    with parent, child:
        try:
            assert parent.poll(25), "Background cleanup did not start"
            obsolete = parent.recv().split("/")[-1]
            process.join(5)
            assert not process.is_alive(), "Shutdown did not stop a blocked storage call"
            assert process.exitcode == (1 if blocked else 0)
        finally:
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()

    capture = DuckDBCapture(tmp_path)
    try:
        key = f"{TRACE.hex()}/{obsolete}"
        before = [item["path"] for item in capture.store.list()]
        assert (key in before) is blocked
        with capture.read() as db:
            pending = db.execute("SELECT 1 FROM recording_writes WHERE artifact = ?", [obsolete]).fetchone()
        assert (pending is not None) is blocked
        capture.recover_artifacts()
        assert key not in [item["path"] for item in capture.store.list()]
        with capture.read() as db:
            current = db.execute("SELECT artifact FROM recording_refs WHERE trace_id = ?", [TRACE.hex()]).fetchone()[0]
        assert capture.store.read_bytes(f"{TRACE.hex()}/{current}") == recording()[:-2] + b"\x01\x00"
    finally:
        capture.close()


@pytest.mark.parametrize("has_journal", [False, True])
def test_start_rejects_a_recording_without_a_write_journal_entry(tmp_path, has_journal):
    database = tmp_path / "finchvox.duckdb"
    with duckdb.connect(database) as connection:
        connection.execute("CREATE TABLE recording_refs (trace_id VARCHAR, artifact VARCHAR, playback_start BIGINT)")
        connection.execute("INSERT INTO recording_refs VALUES ('saved-call', 'original.wav', 42)")
        if has_journal:
            connection.execute("ALTER TABLE recording_refs ADD COLUMN size_bytes BIGINT")
            connection.execute("CREATE TABLE recording_writes (trace_id VARCHAR, artifact VARCHAR, uncertain BOOLEAN)")
    with pytest.raises(RecordingStoreMismatch, match="start with a clean data directory"):
        UnifiedServer(data_dir=tmp_path)
    assert not (tmp_path / "recording-store.json").exists()
    with duckdb.connect(database) as connection:
        assert connection.execute("SELECT artifact FROM recording_refs").fetchone() == ("original.wav",)


def test_start_rejects_an_unversioned_analysis_schema(tmp_path):
    with duckdb.connect(tmp_path / "finchvox.duckdb") as connection:
        connection.execute("CREATE TABLE sessions (session_id VARCHAR PRIMARY KEY, start_time BIGINT)")
    with pytest.raises(RecordingStoreMismatch, match="start with a clean data directory"):
        UnifiedServer(data_dir=tmp_path)
    assert not (tmp_path / "recording-store.json").exists()


def test_start_rejects_evidence_tables_with_missing_columns(tmp_path):
    DuckDBCapture(tmp_path).close()
    with duckdb.connect(tmp_path / "finchvox.duckdb") as connection:
        connection.execute("ALTER TABLE recording_refs DROP COLUMN size_bytes")
    with pytest.raises(RecordingStoreMismatch, match="layout that doesn't match"):
        UnifiedServer(data_dir=tmp_path)


def saved_call(data_dir):
    """A capture holding one LiveKit call, its replies and spans projected."""
    capture = DuckDBCapture(data_dir)
    capture.export_traces(ExportTraceServiceRequest.FromString(traces()))
    return capture


def analysis_rows(data_dir):
    with duckdb.connect(data_dir / "finchvox.duckdb", read_only=True) as connection:
        return {
            table: connection.execute(f"SELECT * FROM analysis.{table} ORDER BY ALL").fetchall()
            for table in ("traces", "turns", "spans")
        }


def test_a_changed_analysis_layout_is_rebuilt_from_the_saved_call(tmp_path):
    saved_call(tmp_path).close()
    expected = analysis_rows(tmp_path)
    assert expected["turns"]
    with duckdb.connect(tmp_path / "finchvox.duckdb") as connection:
        connection.execute("ALTER TABLE analysis.traces DROP COLUMN duration_ms")
        connection.execute("DELETE FROM analysis.turns")
    DuckDBCapture(tmp_path).close()
    assert analysis_rows(tmp_path) == expected


def test_a_new_analysis_version_rebuilds_rows(tmp_path, monkeypatch):
    saved_call(tmp_path).close()
    expected = analysis_rows(tmp_path)
    with duckdb.connect(tmp_path / "finchvox.duckdb") as connection:
        connection.execute("DELETE FROM analysis.turns")
    DuckDBCapture(tmp_path).close()
    assert analysis_rows(tmp_path)["turns"] == []  # Same version and layout: nothing to rebuild.

    monkeypatch.setattr(duckdb_analysis, "ANALYSIS_VERSION", duckdb_analysis.ANALYSIS_VERSION + 1)
    DuckDBCapture(tmp_path).close()
    assert analysis_rows(tmp_path) == expected
    with duckdb.connect(tmp_path / "finchvox.duckdb", read_only=True) as connection:
        assert connection.execute("SELECT analysis_version FROM analysis.index_state").fetchone() == (
            duckdb_analysis.ANALYSIS_VERSION,
        )


def test_an_interrupted_rebuild_keeps_the_previous_tables(tmp_path, monkeypatch):
    saved_call(tmp_path).close()
    before = analysis_rows(tmp_path)
    monkeypatch.setattr(duckdb_analysis, "ANALYSIS_VERSION", duckdb_analysis.ANALYSIS_VERSION + 1)

    def fail(*args, **kwargs):
        raise RuntimeError("stopped during the rebuild")

    with monkeypatch.context() as patch:
        patch.setattr(duckdb_analysis.DuckDBAnalysis, "replace", fail)
        with pytest.raises(RuntimeError, match="stopped during the rebuild"):
            DuckDBCapture(tmp_path)
    assert analysis_rows(tmp_path) == before
    with duckdb.connect(tmp_path / "finchvox.duckdb", read_only=True) as connection:
        assert connection.execute("SELECT analysis_version FROM analysis.index_state").fetchone() == (
            duckdb_analysis.ANALYSIS_VERSION - 1,
        )
    DuckDBCapture(tmp_path).close()
    assert analysis_rows(tmp_path) == before


def test_a_folder_from_0_0_19_is_sent_to_0_0_20_without_changes(tmp_path):
    capture = saved_call(tmp_path)
    accounts = SharedAccounts(capture)
    accounts.redeem("setup", accounts.setup_code(), "owner", "a long synthetic password")
    capture.close()
    # 0.0.19 stamped its evidence tables as version 2.
    with duckdb.connect(tmp_path / "finchvox.duckdb") as connection:
        connection.execute("UPDATE finchvox_schema SET version = 2")

    def contents():
        with duckdb.connect(tmp_path / "finchvox.duckdb", read_only=True) as connection:
            return [connection.execute(query).fetchall() for query in (
                "SELECT * FROM finchvox_schema", "SELECT * FROM shared.accounts",
                "SELECT trace_id FROM call_traces ORDER BY trace_id", "SELECT * FROM analysis.index_state",
            )]

    before = contents()
    with pytest.raises(RecordingStoreMismatch, match=r"Nothing was changed\. Start Finchvox 0\.0\.20 on it once"):
        DuckDBCapture(tmp_path)
    assert contents() == before
    assert before[2]


def test_a_0_0_20_database_file_is_renamed_once_and_opened_in_place_offline(tmp_path):
    saved_call(tmp_path).close()
    before = analysis_rows(tmp_path)
    (tmp_path / "finchvox.duckdb").rename(tmp_path / "evidence.duckdb")
    # The offline CLI only reads: it opens the old name and renames nothing.
    DuckDBCapture(tmp_path, existing_only=True).close()
    assert (tmp_path / "evidence.duckdb").is_file() and not (tmp_path / "finchvox.duckdb").exists()
    # A server start renames it, and the saved calls are still there.
    DuckDBCapture(tmp_path).close()
    assert not (tmp_path / "evidence.duckdb").exists()
    assert analysis_rows(tmp_path) == before
    # Two databases are refused rather than guessed between.
    shutil.copyfile(tmp_path / "finchvox.duckdb", tmp_path / "evidence.duckdb")
    with pytest.raises(RecordingStoreMismatch, match="Both"):
        DuckDBCapture(tmp_path)


def test_a_later_evidence_version_upgrades_saved_calls_in_place(tmp_path, monkeypatch):
    saved_call(tmp_path).close()
    before = analysis_rows(tmp_path)
    # A future build adds a column: its creation code and its one migration agree.
    added = "ALTER TABLE raw_logs ADD COLUMN note VARCHAR"
    create = duckdb_capture._create_evidence_tables

    def create_next(db):
        create(db)
        db.execute(added)

    monkeypatch.setattr(duckdb_capture, "_create_evidence_tables", create_next)
    monkeypatch.setattr(duckdb_capture, "SCHEMA_VERSION", duckdb_capture.SCHEMA_VERSION + 1)
    monkeypatch.setattr(duckdb_capture, "_MIGRATIONS", {duckdb_capture.SCHEMA_VERSION - 1: (added,)})
    DuckDBCapture(tmp_path).close()
    with duckdb.connect(tmp_path / "finchvox.duckdb", read_only=True) as connection:
        assert connection.execute("SELECT version FROM finchvox_schema").fetchone() == (duckdb_capture.SCHEMA_VERSION,)
        assert "note" in [row[0] for row in connection.execute("DESCRIBE raw_logs").fetchall()]
    assert analysis_rows(tmp_path) == before  # The saved calls are still there.
    DuckDBCapture(tmp_path).close()  # Opening again changes nothing.


def test_an_evidence_version_without_a_migration_or_from_a_newer_build_is_refused(tmp_path, monkeypatch):
    saved_call(tmp_path).close()
    monkeypatch.setattr(duckdb_capture, "SCHEMA_VERSION", duckdb_capture.SCHEMA_VERSION + 1)
    with pytest.raises(RecordingStoreMismatch, match="cannot upgrade"):
        DuckDBCapture(tmp_path)
    monkeypatch.setattr(duckdb_capture, "SCHEMA_VERSION", duckdb_capture.SCHEMA_VERSION - 2)
    with pytest.raises(RecordingStoreMismatch, match="newer Finchvox"):
        DuckDBCapture(tmp_path)


def test_a_changed_layout_without_a_migration_is_refused(tmp_path):
    saved_call(tmp_path).close()
    with duckdb.connect(tmp_path / "finchvox.duckdb") as connection:
        connection.execute("ALTER TABLE raw_logs ADD COLUMN unexpected VARCHAR")
    with pytest.raises(RecordingStoreMismatch, match="layout that doesn't match"):
        DuckDBCapture(tmp_path)


def test_offline_capture_does_not_create_a_store_at_a_mistyped_path(tmp_path):
    missing = tmp_path / "typo"
    with pytest.raises(FileNotFoundError, match="finchvox.duckdb"):
        DuckDBCapture(missing, existing_only=True)
    assert not missing.exists()


def test_offline_capture_cannot_claim_a_new_store_for_an_existing_database(tmp_path):
    DuckDBCapture(tmp_path).close()
    binding = tmp_path / BINDING_FILE
    marker = tmp_path / "recordings" / OWNER_KEY
    binding.unlink()
    marker.unlink()

    with pytest.raises(RecordingStoreMismatch, match=BINDING_FILE):
        DuckDBCapture(tmp_path, existing_only=True)
    assert not binding.exists()
    assert not marker.exists()


@pytest.mark.parametrize("backend", ["s3"])
def test_the_same_call_replays_from_s3_storage(tmp_path, store_factory):
    store = store_factory()
    data_dir = tmp_path / "live"
    with client_for(UnifiedServer(data_dir=data_dir, store=store)) as client:
        assert upload_recording(client, recording()).status_code == 202
        send(client, "traces", traces())
        send(client, "logs", logs())
        wait_for_call(client)
        expected = evidence(client)
        assert len(store.list(f"{namespace(TRACE.hex())}/")) == 1
        assert client.get(audio_url(SESSION)).content == recording()
        archive = client.get(f"{SESSION}/download")
        assert archive.status_code == 200
        with ZipFile(io.BytesIO(archive.content)) as zipped:
            assert zipped.read(f"{SESSION_ID}/audio.wav") == recording()

    with client_for(UnifiedServer(data_dir=tmp_path / "import", store=store_factory("import"))) as client:
        imported = client.post("/api/sessions/upload", files={"file": ("session.zip", archive.content)})
        assert imported.status_code == 200, imported.text
        assert client.get(audio_url(SESSION)).content == recording()

    with client_for(UnifiedServer(data_dir=data_dir, store=store)) as client:
        assert evidence(client) == expected

    with client_for(UnifiedServer(data_dir=data_dir, store=store)) as client:
        assert client.delete(SESSION).status_code == 204
        assert client.get(f"{SESSION}/trace").status_code == 404
        assert client.get(audio_url(SESSION)).status_code == 404

    with client_for(UnifiedServer(data_dir=data_dir, store=store)) as client:
        assert client.get(f"{SESSION}/trace").status_code == 404
    assert store.list(f"{namespace(TRACE.hex())}/") == []


@pytest.mark.parametrize("backend", ["s3"])
@pytest.mark.parametrize("stage", ["journaled", "stored", "settled", "published"])
def test_s3_recording_publication_survives_process_kill(tmp_path, stage, store_factory, s3_environment):
    store = store_factory()
    s3 = {**s3_environment, "bucket": store.identity["bucket"], "prefix": store.identity["prefix"]}
    data_dir = tmp_path / "capture"
    prefix = f"{namespace(TRACE.hex())}/"
    _kill_at(data_dir, stage, s3)
    assert len(store.list(prefix)) == (0 if stage == "journaled" else 1)
    with client_for(UnifiedServer(data_dir=data_dir, store=store)) as client:
        if stage == "published":
            assert client.get(audio_url(SESSION)).content == recording()
        else:
            assert client.get(audio_url(SESSION)).status_code == 404
            assert store.list(prefix) == []
        assert put_recording(client, recording()).status_code == 204
        assert client.get(audio_url(SESSION)).content == recording()
        assert len(store.list(prefix)) == 1


def test_delete_wins_over_a_replacement_in_flight(tmp_path, store_factory, monkeypatch):
    store = store_factory()
    server = UnifiedServer(data_dir=tmp_path, store=store)
    old = recording()
    replacement = old[:-2] + b"\x01\x00"
    with client_for(server) as client, ThreadPoolExecutor(max_workers=2) as pool:
        send(client, "traces", traces())
        assert put_recording(client, old).status_code == 204
        replacing, hidden, proceed = Event(), Event(), Event()
        put = store.put
        purge = server.capture.purge_deleted

        def pause_put(*args):
            replacing.set()
            assert proceed.wait(10)
            put(*args)

        def signal_hidden(*args):
            hidden.set()
            purge(*args)

        monkeypatch.setattr(store, "put", pause_put)
        monkeypatch.setattr(server.capture, "purge_deleted", signal_hidden)
        upload = pool.submit(put_recording, client, replacement)
        try:
            assert replacing.wait(10)
            removal = pool.submit(client.delete, SESSION)
            assert hidden.wait(10)
            assert client.get(audio_url(SESSION)).status_code == 404
            assert removal.result(timeout=2).status_code == 202
        finally:
            proceed.set()
        assert upload.result(timeout=10).status_code == 404
        assert client.delete(SESSION).status_code == 204
        assert not store.list(f"{namespace(TRACE.hex())}/")


@pytest.mark.parametrize("upload_kind", ["explicit", "redirected", "report_only"])
def test_old_upload_cannot_replace_evidence_imported_from_zip(tmp_path, store_factory, monkeypatch, upload_kind):
    store = store_factory()
    server = UnifiedServer(data_dir=tmp_path, store=store)
    old = recording()
    replacement = old[:-2] + b"\x01\x00"
    attached = Event()
    attach = server.recordings._attach

    async def signal_attachment(path):
        await attach(path)
        if not path.exists():
            attached.set()

    monkeypatch.setattr(server.recordings, "_attach", signal_attachment)
    with client_for(server) as client:
        def send_old():
            if upload_kind == "explicit":
                assert put_recording(client, old).status_code == 204
            else:
                if upload_kind == "report_only":
                    header = MetricsRecordingHeader(job_id=JOB, session_summary=json.dumps(report()))
                    response = client.post(
                        "/ingest/livekit/observability/recordings/v0",
                        files={"header": ("header", header.SerializeToString())}, headers=client.upload,
                    )
                else:
                    response = upload_recording(client, old)
                assert response.status_code == 202
                assert attached.wait(10)
                attached.clear()

        send(client, "traces", traces(span_measurement=False))
        send_old()
        exported = client.get(f"{SESSION}/download")
        destination = io.BytesIO()
        with ZipFile(io.BytesIO(exported.content)) as source, ZipFile(destination, "w") as archive:
            for name in source.namelist():
                if name.endswith("/audio.wav"):
                    continue
                content = source.read(name)
                if name.endswith("/livekit_report.json"):
                    summary = json.loads(content)
                    summary["chat_history"]["items"][0]["metrics"]["e2e_latency"] = 3.5
                    content = json.dumps(summary)
                archive.writestr(name, content)
            archive.writestr(f"{SESSION_ID}/audio.wav", replacement)
        assert client.post("/api/sessions/upload", files={"file": ("replacement.zip", destination.getvalue())}).status_code == 200
        server.capture.reconcile_recordings()
        assert len(store.list(f"{namespace(TRACE.hex())}/")) == 1
        send_old()
        assert len(store.list(f"{namespace(TRACE.hex())}/")) == 1
        assert client.get(audio_url(SESSION)).content == replacement
        if upload_kind != "explicit":
            assert analysis(client, "turns", filters=TIMED).json()["rows"][0]["reply_latency_ms"] == 3500


def test_case_distinct_zip_traces_have_separate_recordings(tmp_path, store_factory):
    server = UnifiedServer(data_dir=tmp_path, store=store_factory())
    audio = recording()
    with client_for(server) as client:
        for trace_id, alias in (("Demo", "first"), ("demo", "second")):
            span = {
                "trace_id_hex": trace_id, "span_id_hex": ROOT.hex(), "name": "test",
                "start_time_unix_nano": START, "end_time_unix_nano": START + 1,
            }
            bundle = io.BytesIO()
            with ZipFile(bundle, "w") as archive:
                archive.writestr(f"{alias}/trace_{alias}.jsonl", json.dumps(span))
                archive.writestr(f"{alias}/audio.wav", audio)
            response = client.post("/api/sessions/upload", files={"file": ("session.zip", bundle.getvalue())})
            assert response.status_code == 200, response.text
            assert client.get(f"/api/v1/sessions/{alias}/audio").content == audio

        keys = [item["path"].casefold() for item in server.capture.store.list() if item["path"].endswith(".wav")]
        assert len(set(keys)) == 2
        assert client.delete("/api/sessions/first").status_code == 204
        assert client.get("/api/v1/sessions/second/audio").content == audio


@pytest.mark.parametrize("backend", ["s3"])
def test_late_s3_put_is_reconciled_while_deleted_call_stays_hidden(tmp_path, store_factory, monkeypatch):
    store = store_factory()
    server = UnifiedServer(data_dir=tmp_path, store=store)
    path = tmp_path / "audio.wav"
    path.write_bytes(recording())
    prefix = f"{namespace(TRACE.hex())}/"
    key = f"{prefix}{server.capture._artifact_name(path)}"
    with client_for(server, raise_server_exceptions=False) as client:
        send(client, "traces", traces())
        with monkeypatch.context() as patch:
            def timeout(*args):
                raise TimeoutError("response lost")

            patch.setattr(store, "put", timeout)
            assert put_recording(client, recording()).status_code == 500
        deletion = client.delete(SESSION)
        assert deletion.status_code == 202
        assert deletion.json() == {"status": "cleanup_pending"}
        assert store.list(prefix) == []

        store.put(key, path)  # The provider finishes the earlier write after deletion.
        server.capture.reconcile_recordings()
        assert store.list(prefix) == []
        assert client.get(audio_url(SESSION)).status_code == 404
        assert client.delete(SESSION).status_code == 202
        with server.capture.read() as db:
            assert db.execute("SELECT purged FROM deleted_traces WHERE trace_id = ?", [SESSION_ID]).fetchone() == (False,)
    capture = DuckDBCapture(tmp_path, store)
    try:
        with pytest.raises(FileNotFoundError):
            capture.confirm_deleted_recording_writes_settled("unknown")
        # The test controls the provider outcome: the simulated late write is finished.
        assert capture.confirm_deleted_recording_writes_settled(SESSION_ID)
    finally:
        capture.close()
    with client_for(UnifiedServer(data_dir=tmp_path, store=store)) as client:
        assert client.delete(SESSION).status_code == 204
        assert store.list(prefix) == []


def test_delete_retries_until_storage_cleanup_succeeds(tmp_path, monkeypatch):
    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server) as client:
        send(client, "traces", traces())
        assert put_recording(client, recording()).status_code == 204
        with monkeypatch.context() as patch:
            def unavailable(*args):
                raise OSError("storage unavailable")

            patch.setattr(server.capture.store, "delete", unavailable)
            assert client.delete(SESSION).status_code == 202
            assert client.get(audio_url(SESSION)).status_code == 404
        assert client.delete(SESSION).status_code == 204
        assert client.delete(SESSION).status_code == 204
        assert not server.capture.store.list(f"{namespace(TRACE.hex())}/")


@pytest.mark.parametrize("backend", ["s3"])
def test_older_s3_database_cannot_open_live_prefix(tmp_path, store_factory):
    live_dir = tmp_path / "live"
    store = store_factory()
    kept_trace = b"\x33" * 16
    kept_route = f"/api/sessions/{stored(kept_trace.hex())}"
    before = recording()
    after = before[:-2] + b"\x01\x00"
    with client_for(UnifiedServer(data_dir=live_dir, store=store)) as client:
        send(client, "traces", traces())
        request = ExportTraceServiceRequest.FromString(traces())
        for span in request.resource_spans[0].scope_spans[0].spans:
            span.trace_id = kept_trace
        request.resource_spans[0].scope_spans[0].spans[0].attributes[0].value.string_value = "AJ_kept"
        send(client, "traces", request.SerializeToString())
        for trace_id in (kept_trace, TRACE):
            assert put_recording(client, before, trace_id.hex()).status_code == 204
    backup = tmp_path / "backup"
    shutil.copytree(live_dir, backup)
    isolated_store = store_factory("isolated")
    for object_info in store.list():
        key = object_info["path"]
        path = tmp_path / "backup-object"
        store.download(key, path)
        isolated_store.put(key, path)

    server = UnifiedServer(data_dir=live_dir, store=store)
    ledger = tmp_path / "current-deletions.json"
    with client_for(server) as client:
        assert put_recording(client, after, kept_trace.hex()).status_code == 204
        assert client.delete(SESSION).status_code == 204
        server.capture.write_deletion_ledger(ledger)
        with pytest.raises(RecordingStoreMismatch, match="snapshot"):
            DuckDBCapture(backup, store)
        assert client.get(audio_url(kept_route)).content == after
    restored = DuckDBCapture(backup, isolated_store, isolated_restore=True)
    try:
        wrong = tmp_path / "wrong-deletions.json"
        wrong.write_text(json.dumps({**json.loads(ledger.read_text()), "store_id": "other"}), encoding="utf-8")
        with pytest.raises(ValueError, match="different recording store"):
            restored.apply_deletion_ledger(wrong)
        restored.apply_deletion_ledger(ledger)
    finally:
        restored.close()
    with client_for(UnifiedServer(data_dir=backup, store=isolated_store)) as client:
        assert client.get(f"{SESSION}/trace").status_code == 404
        assert client.get(audio_url(SESSION)).status_code == 404
        assert client.get(audio_url(kept_route)).content == before
        assert client.get(
            f"/api/v1/sessions/{stored(kept_trace.hex())}/spans/{TURN.hex()}", headers=client.timing,
        ).status_code == 200
        assert analysis(client, "spans").json()["total_count"] == 3
        assert put_recording(client, before).status_code == 404
    assert isolated_store.list(f"{namespace(TRACE.hex())}/") == []
    with client_for(UnifiedServer(data_dir=live_dir, store=store)) as client:
        assert client.get(audio_url(kept_route)).content == after


def test_failed_commit_cleanup_can_race_a_retry_without_removing_published_bytes(tmp_path, monkeypatch):
    capture = DuckDBCapture(tmp_path)
    trace_id = TRACE.hex()
    path = tmp_path / "audio.wav"
    path.write_bytes(recording())
    artifact = capture._artifact_name(path)
    real_write = capture.write
    calls = 0

    @contextmanager
    def fail_publication_commit():
        nonlocal calls
        with real_write():
            yield
            calls += 1
            if calls == 3:
                raise duckdb.TransactionException("commit failed")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(capture, "write", fail_publication_commit)
            with pytest.raises(duckdb.TransactionException):
                capture.store_recording(trace_id, path)
        assert capture.store.recording(trace_id, artifact).size() == len(recording())
        cleanup_reached_delete, allow_delete, retry_started = Event(), Event(), Event()
        delete = capture.store.delete

        def paused_delete(key):
            cleanup_reached_delete.set()
            assert allow_delete.wait(10)
            delete(key)

        def retry():
            retry_started.set()
            capture.store_recording(trace_id, path)

        monkeypatch.setattr(capture.store, "delete", paused_delete)
        with ThreadPoolExecutor(max_workers=2) as pool:
            cleanup = pool.submit(capture.reconcile_recordings)
            try:
                assert cleanup_reached_delete.wait(10)
                retrying = pool.submit(retry)
                assert retry_started.wait(10)
            finally:
                allow_delete.set()
            cleanup.result(timeout=10)
            retrying.result(timeout=10)
        assert capture.store.read_bytes(f"{trace_id}/{artifact}") == recording()
        with capture.read() as db:
            assert db.execute("SELECT artifact FROM recording_refs").fetchone() == (artifact,)
    finally:
        capture.close()


def test_restore_before_deletion_applies_later_ledger_before_serving(tmp_path):
    source = tmp_path / "live"
    with client_for(UnifiedServer(data_dir=source)) as client:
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
        assert put_recording(client, recording(), other_trace.hex()).status_code == 204

    restored = tmp_path / "restored"
    shutil.copytree(source / "recordings", restored / "recordings")
    shutil.copyfile(source / "finchvox.duckdb", restored / "finchvox.duckdb")
    shutil.copyfile(source / "recording-store.json", restored / "recording-store.json")
    _kill_at(source, "hidden")
    assert list((source / "recordings" / namespace(TRACE.hex())).iterdir())
    with client_for(UnifiedServer(data_dir=source)) as client:
        assert client.get(audio_url(SESSION)).status_code == 404
        assert not (source / "recordings" / namespace(TRACE.hex())).exists()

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
    with client_for(UnifiedServer(data_dir=restored)) as client:
        for removed in (TRACE, related_id):
            assert client.get(f"/api/sessions/{stored(removed.hex())}/trace").status_code == 404
            assert not (restored / "recordings" / namespace(removed.hex())).exists()
        assert client.get(audio_url(SESSION)).status_code == 404
        assert client.get(f"/api/v1/sessions/{stored(other_trace.hex())}/audio").content == recording()
        rows = analysis(client, "spans").json()["rows"]
        assert len(rows) == 3
        assert all(row["session_id"] == stored(other_trace.hex()) for row in rows)
        assert upload_recording(client, recording()).status_code == 400
        send(client, "traces", traces())
        send(client, "logs", logs())
        assert client.get(f"{SESSION}/trace").status_code == 404


def test_recording_replacement_preserves_previous_bytes_and_timing_until_commit(tmp_path, monkeypatch):
    server = UnifiedServer(data_dir=tmp_path)
    old_audio = recording()
    new_audio = old_audio[:-2] + b"\x01\x00"
    with client_for(server, raise_server_exceptions=False) as client:
        send(client, "traces", traces())
        summary = report()
        assert upload_report(client, summary).status_code == 202
        wait_for_report(client)
        assert put_recording(client, old_audio).status_code == 204
        replacement_start = 1796893200750000123
        summary["audio_recording_started_at"] = replacement_start
        assert upload_report(client, summary).status_code == 202
        wait_for_report(client, start=replacement_start)

        def fail_copy(*args):
            raise OSError("simulated recording copy failure")

        with monkeypatch.context() as patch:
            patch.setattr(server.capture.store, "put", fail_copy)
            assert put_recording(client, new_audio).status_code == 500
        assert client.get(audio_url(SESSION)).content == old_audio
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == 1796893200500000000
        assert put_recording(client, new_audio).status_code == 204
        assert put_recording(client, old_audio).status_code == 204
        assert client.get(audio_url(SESSION)).content == new_audio
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == replacement_start

    recordings = tmp_path / "recordings" / namespace(TRACE.hex())
    assert len(list(recordings.iterdir())) == 2
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        assert [path.read_bytes() for path in recordings.iterdir()] == [new_audio]
        assert client.get(audio_url(SESSION)).content == new_audio


def test_slow_audio_uses_the_report_start_at_journaling(tmp_path, monkeypatch):
    server = UnifiedServer(data_dir=tmp_path)
    uploading, resume = Event(), Event()
    put = server.capture.store.put

    def paused_put(*args):
        uploading.set()
        assert resume.wait(10)
        put(*args)

    monkeypatch.setattr(server.capture.store, "put", paused_put)
    with client_for(server) as client, ThreadPoolExecutor(max_workers=1) as pool:
        send(client, "traces", traces())
        summary = report()
        assert upload_report(client, summary).status_code == 202
        wait_for_report(client)
        request = pool.submit(put_recording, client, recording())
        try:
            assert uploading.wait(10)
            # The replacement report is queued while the recording write is paused.
            summary["audio_recording_started_at"] = 1796893203
            assert upload_report(client, summary).status_code == 202
        finally:
            resume.set()
        assert request.result(timeout=10).status_code == 204
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == 1796893200500000000
        # The queued report then attaches without moving the published recording's start.
        wait_for_report(client, start=1796893203)
        assert client.get(f"{SESSION}/trace").json()["audio_start_time_unix_nano"] == 1796893200500000000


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
    with client_for(UnifiedServer(data_dir=tmp_path / "first")) as client:
        for session_id in (alias, saved_pipecat.SESSION_ID, alias):
            response = client.post("/api/sessions/upload", files={"file": ("session.zip", sources[session_id])})
            assert response.status_code == 200, response.text
        expected = evidence(client, alias)
        pipecat_audio = client.get(audio_url(pipecat_view)).content
        pipecat_expected = {kind: client.get(f"{pipecat_view}/{kind}").json()
                            for kind in ("conversation", "logs", "trace")}
        assert client.get(audio_url(backup_view)).content == recording()
        assert client.get(f"{backup_view}/environment").json() == {"sdk": "synthetic"}
        assert f"/sessions/{alias}#trace?span={TURN.hex()}" in json.dumps(expected["spans"])
        downloads = {path: client.get(f"{path}/download").content for path in (backup_view, pipecat_view)}

    with client_for(UnifiedServer(data_dir=tmp_path / "round-trip")) as client:
        for path, archive_bytes in downloads.items():
            response = client.post("/api/sessions/upload", files={"file": ("session.zip", archive_bytes)})
            assert response.status_code == 200, response.text
            assert response.json()["session_id"] == path.split("/")[-1]
        assert evidence(client, alias) == expected
        assert client.get(audio_url(pipecat_view)).content == pipecat_audio
        for kind, content in pipecat_expected.items():
            assert client.get(f"{pipecat_view}/{kind}").json() == content
        assert client.delete(backup_view).status_code == 204
        response = client.post("/api/sessions/upload", files={"file": ("session.zip", downloads[backup_view])})
        assert response.status_code == 400


def test_early_related_trace_and_report_measurement_are_published_with_the_call(tmp_path):
    related_id = b"\x22" * 16
    related_path = f"/api/sessions/{stored(related_id.hex())}/trace"
    request = ExportTraceServiceRequest()
    request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=related_id, span_id=ROOT, name="job_shutdown",
        start_time_unix_nano=START, end_time_unix_nano=START + 2,
        attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=JOB))],
    )
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        send(client, "traces", request.SerializeToString())
        assert client.get(related_path).status_code == 404
        assert upload_recording(client, recording()).status_code == 202
        send(client, "traces", traces(span_measurement=False))
        assert client.get(related_path).status_code == 200
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            rows = analysis(client, "turns", filters=TIMED).json()["rows"]
            if rows:
                break
            time.sleep(0.02)
        assert len(rows) == 1
        assert rows[0]["reply_latency_source"] == "livekit_session_report"
        assert rows[0]["reply_latency_ms"] == 2500
        assert client.delete(SESSION).status_code == 204
        assert client.get(related_path).status_code == 404
        assert analysis(client, "turns").json()["total_count"] == 0


def test_a_separate_shutdown_trace_appears_inside_its_call(tmp_path):
    # LiveKit Agents 1.9 starts job_shutdown in a new trace that carries the call's job ID.
    related_id = b"\x22" * 16
    request = ExportTraceServiceRequest()
    request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=related_id, span_id=SHUTDOWN, name="job_shutdown",
        start_time_unix_nano=START + 4_000_000_000, end_time_unix_nano=START + 4_064_000_000,
        attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=JOB))],
    )
    shutdown_logs = ExportLogsServiceRequest()
    shutdown_logs.resource_logs.add().scope_logs.add().log_records.add(
        trace_id=related_id, span_id=SHUTDOWN, time_unix_nano=START + 4_000_000_001,
        body=AnyValue(string_value="Synthetic job closed"),
    )
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        send(client, "traces", traces())
        send(client, "logs", logs())
        send(client, "traces", request.SerializeToString())
        send(client, "logs", shutdown_logs.SerializeToString())

        listed = client.get("/api/sessions").json()
        assert [row["session_id"] for row in listed["sessions"]] == [SESSION_ID]
        assert listed["sessions"][0]["log_count"] == 3

        replay = client.get(f"{SESSION}/trace").json()
        assert [span["name"] for span in replay["spans"]] == [
            "agent_session", "agent_turn", "llm_request", "job_shutdown",
        ]
        last_log = client.get(f"{SESSION}/logs").json()["logs"][-1]
        assert last_log["body"] == {"string_value": "Synthetic job closed"}
        # An address saved before the fix opens the whole call.
        assert client.get(f"/api/sessions/{stored(related_id.hex())}/trace").json() == replay

        # The ZIP keeps the conversation trace alone, so it can be imported again.
        with ZipFile(io.BytesIO(client.get(f"{SESSION}/download").content)) as archive:
            saved = archive.read(f"{SESSION_ID}/trace_{SESSION_ID}.jsonl").decode()
        assert "job_shutdown" not in saved


@pytest.mark.parametrize("anchor_order", ["before_late_job", "after_late_job", "already_deleted", "conflicting_jobs"])
def test_late_job_metadata_classifies_a_provisional_trace(tmp_path, anchor_order):
    related_id = b"\x22" * 16
    related_path = f"/api/sessions/{stored(related_id.hex())}/trace"
    request = ExportTraceServiceRequest()
    spans = request.resource_spans.add().scope_spans.add().spans
    spans.add(trace_id=related_id, span_id=SHUTDOWN, name="job_shutdown",
              start_time_unix_nano=START, end_time_unix_nano=START + 2)
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        if anchor_order in ("before_late_job", "already_deleted"):
            send(client, "traces", traces())
        send(client, "traces", request.SerializeToString())
        assert client.get(related_path).status_code == 200
        if anchor_order == "already_deleted":
            assert client.delete(SESSION).status_code == 204

        del spans[:]
        spans.add(trace_id=related_id, span_id=LATE, name="late_job_metadata",
                  start_time_unix_nano=START + 2, end_time_unix_nano=START + 3,
                  attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=JOB))])
        result = ExportTraceServiceResponse.FromString(send(client, "traces", request.SerializeToString()).content)
        assert result.partial_success.rejected_spans == int(anchor_order == "already_deleted")

        if anchor_order == "conflicting_jobs":
            spans[0].span_id = MODEL
            spans[0].attributes[0].value.string_value = "AJ_other"
            assert not send(client, "traces", request.SerializeToString()).content
            send(client, "traces", traces())
            assert client.delete(SESSION).status_code == 204
            assert client.get(related_path).status_code == 200
            return

        if anchor_order != "already_deleted":
            if anchor_order == "after_late_job":
                send(client, "traces", traces())
            # Once linked by job ID, the trace's own address opens the whole call.
            assert [span["name"] for span in client.get(related_path).json()["spans"]] == [
                "agent_session", "agent_turn", "llm_request", "job_shutdown", "late_job_metadata",
            ]
            assert client.delete(SESSION).status_code == 204
        assert client.get(related_path).status_code == 404


@pytest.mark.parametrize("span_measurement", [False, True])
def test_report_without_changed_analysis_keeps_cursor_valid(tmp_path, span_measurement):
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        send(client, "traces", traces(span_measurement=span_measurement))
        before = analysis(client, "spans", limit=1).json()
        summary = report()
        summary.pop("chat_history")
        assert upload_report(client, summary).status_code == 202
        wait_for_report(client)
        assert analysis(client, "spans", limit=1, cursor=before["next_cursor"]).status_code == 200


@asynccontextmanager
async def serve(make_server):
    """Use real loopback HTTP on an ephemeral port.

    The port is chosen first so the server's origin, which access checks
    compare against, is the address the test client actually uses.
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = make_server(port)
        url = f"http://127.0.0.1:{port}"
        http = uvicorn.Server(uvicorn.Config(server.app, log_level="warning", access_log=False))
        task = asyncio.create_task(http.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not http.started:
                    if task.done():
                        await task
                        pytest.fail("Finchvox exited before starting HTTP")
                    await asyncio.sleep(0.01)
            yield server, url
        finally:
            http.should_exit = True
            await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
async def test_python_otlp_and_redirected_uploads_use_the_same_catalog_and_replay(tmp_path):
    pytest.importorskip("livekit.agents")
    audio = tmp_path / "call.wav"
    audio.write_bytes(recording())

    async def export(client, signal, payload, response_type):
        """Standard OTLP/HTTP, as any exporter sends it; nothing may be rejected."""
        response = await client.post(f"/ingest/otlp/v1/{signal}", content=payload, headers=PROTOBUF)
        assert response.status_code == 200, response.text
        assert not response_type.FromString(response.content).HasField("partial_success")

    for mode in ("redirected", "python"):
        def make_server(port, mode=mode):
            return UnifiedServer(data_dir=tmp_path / mode, port=port)

        async with (
            serve(make_server) as (server, url),
            await async_http_client(server, base_url=url) as client,
        ):
            request = ExportTraceServiceRequest.FromString(traces())
            token = upload_token(server)
            if mode == "redirected":
                observability = "/ingest/livekit/observability"
                assert (await client.post(f"{observability}/traces/otlp/v0", content=traces())).content == b""
                assert (await client.post(f"{observability}/logs/otlp/v0", content=logs())).content == b""
                def upload_redirected_audio():
                    with http_client(server, base_url=url) as sync_client:
                        assert upload_recording(sync_client, recording()).status_code == 202

                await asyncio.to_thread(upload_redirected_audio)
            else:
                await export(client, "traces", traces(), ExportTraceServiceResponse)
                await export(client, "logs", logs(), ExportLogsServiceResponse)
                await upload_session_artifacts(report(), audio_path=audio, url=url, token=token)
            environment = await client.put(f"/ingest/v1/calls/{TRACE.hex()}/environment", json={"runtime": "test"})
            assert environment.status_code == 204
            assert (await client.get(f"{SESSION}/environment")).json() == {"runtime": "test"}
            async with asyncio.timeout(8):
                while (await client.get(audio_url(SESSION))).status_code == 404:
                    await asyncio.sleep(0.02)

            def read_evidence():
                with http_client(server, base_url=url) as sync_client:
                    return evidence(sync_client)

            observed = await asyncio.to_thread(read_evidence)
            if mode == "redirected":
                expected = observed
                continue
            assert observed == expected
            # Sending the same call again is a retry and changes nothing.
            await upload_session_artifacts(report(), audio_path=audio, url=url, token=token)
            await export(client, "traces", traces(), ExportTraceServiceResponse)
            await export(client, "logs", logs(), ExportLogsServiceResponse)
            assert await asyncio.to_thread(read_evidence) == expected

            # LiveKit may send a job-only log or a redirected recording before the trace anchor.
            other_trace = b"\x33" * 16
            other_job = "AJ_same_room"
            early = ExportLogsServiceRequest()
            early.resource_logs.add().scope_logs.add().log_records.add(
                time_unix_nano=START, body=AnyValue(string_value="Second job only"),
                attributes=[KeyValue(key="lk.job_id", value=AnyValue(string_value=other_job))],
            )
            await export(client, "logs", early.SerializeToString(), ExportLogsServiceResponse)
            header = MetricsRecordingHeader(job_id=other_job, session_summary=json.dumps(report(other_job)))
            other_audio = recording()[:-2] + b"\x01\x00"
            response = await client.post("/ingest/livekit/observability/recordings/v0", files={
                "header": ("header", header.SerializeToString()),
                "audio": ("other.wav", other_audio),
            })
            assert response.status_code == 202
            other = f"/api/sessions/{stored(other_trace.hex())}"
            assert (await client.get(audio_url(other))).status_code == 404
            for span in request.resource_spans[0].scope_spans[0].spans:
                span.trace_id = other_trace
                if span.name == "agent_session":
                    span.attributes[0].value.string_value = other_job
            await export(client, "traces", request.SerializeToString(), ExportTraceServiceResponse)
            async with asyncio.timeout(8):
                while (attached := await client.get(audio_url(other))).status_code == 404:
                    await asyncio.sleep(0.02)
            assert attached.content == other_audio
            assert (await client.get(f"{other}/logs")).json()["total_count"] == 1
            assert (await client.get(audio_url(SESSION))).content == recording()
            assert (await client.delete(SESSION)).status_code == 204
            # A deleted call's job is retired, so its report is refused rather than queued.
            retired = await client.post("/ingest/v1/livekit/session-report", files={
                "report": ("report.json", json.dumps(report()), "application/json"),
            })
            assert retired.status_code == 400
            assert (await client.get(audio_url(other))).content == other_audio

            # Use Finchvox's real Python SDK configuration and exporters in an isolated process.
            sdk = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", """
import asyncio, logging, sys
import finchvox.livekit as finchvox_livekit
# The URL comes from the arguments and the credential from FINCHVOX_UPLOAD_TOKEN.
provider = finchvox_livekit.init(url=sys.argv[1])
tracer = provider.get_tracer("synthetic")
with tracer.start_as_current_span("agent_session", attributes={"job_id": "AJ_sdk"}) as span:
    trace_id = format(span.get_span_context().trace_id, "032x")
    logging.getLogger("synthetic").warning("Python SDK log")
assert finchvox_livekit.flush(provider)
asyncio.run(finchvox_livekit.upload_session_artifacts(
    {"job_id": "AJ_sdk", "room_id": "RM_test", "audio_recording_started_at": 1796893200.5},
    audio_path=sys.argv[2], url=sys.argv[1],
))
print(trace_id)
""", url, str(audio)],
                env={
                    key: value for key, value in os.environ.items()
                    if key != "LIVEKIT_OBSERVABILITY_URL"
                } | {"FINCHVOX_UPLOAD_TOKEN": token},
                capture_output=True, text=True, timeout=30, check=False,
            )
            assert sdk.returncode == 0, sdk.stderr
            sdk_session = f"/api/sessions/{stored(sdk.stdout.strip().splitlines()[-1])}"
            async with asyncio.timeout(8):
                while (sdk_audio := await client.get(audio_url(sdk_session))).status_code == 404:
                    await asyncio.sleep(0.02)
            assert sdk_audio.content == recording()
            assert "Python SDK log" in (await client.get(f"{sdk_session}/logs")).text


@pytest.mark.asyncio
async def test_duckdb_accepts_the_installed_livekit_sdks_redirected_uploads(tmp_path):
    pytest.importorskip("livekit.agents")
    from tests.test_livekit_observability_url import upload_with_livekit_sdk

    audio_path = tmp_path / "call.wav"
    audio_path.write_bytes(recording())
    async with serve(
        lambda port: UnifiedServer(data_dir=tmp_path / "capture", port=port)
    ) as (server, url):
        # The credential travels in the path, as LIVEKIT_OBSERVABILITY_URL carries it.
        await asyncio.to_thread(
            upload_with_livekit_sdk, livekit_url(server, "compat", origin=url), audio_path,
        )
        async with await async_http_client(server, base_url=url) as client:
            [session] = (await client.get("/api/sessions")).json()["sessions"]
            path = f"/api/sessions/{session['session_id']}"
            async with asyncio.timeout(8):
                while (audio := await client.get(audio_url(path))).status_code == 404:
                    await asyncio.sleep(0.02)
            assert audio.content == recording()
            assert "مرحبا" in (await client.get(f"{path}/conversation")).text
            log_results = (await client.get(f"{path}/logs")).text
            assert "hello from the agent" in log_results
            assert "outside an active span" in log_results
