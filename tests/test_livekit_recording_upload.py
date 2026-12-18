"""The recording upload LiveKit sends at session end when LIVEKIT_OBSERVABILITY_URL
points at Finchvox: a protobuf header holding the session report, the chat history,
and the audio. The Python integration's JSON ``session-report`` upload joins the
same pending queue.

The deployment comes from the upload credential, so a call these tests write under
``test-worker`` is stored, and replayed, under its namespaced session ID.
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from urllib.parse import urlsplit

import duckdb
import pytest
from livekit.protocol.metrics import MetricsRecordingHeader
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from finchvox.call_catalog import deployment_storage_id
from finchvox.collector import livekit_recording
from finchvox.collector.ingest_routes import deployment_key
from finchvox.config import FinchvoxConfig, MaintenanceSettings
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for, livekit_url, upload_token

TRACE_ID = "0123456789abcdef0123456789abcdef"
OTHER_TRACE_ID = "fedcba9876543210fedcba9876543210"
JOB_ID = "AJ_recording"
WORKER = "test-worker"
DEPLOYMENT = deployment_key(WORKER)
SDK_JWT = "Bearer eyJhbGciOiJIUzI1NiJ9.do-not-store-me.signature"
SDK_RECORDING = "/ingest/livekit/observability/recordings/v0"
AUDIO = b"OggS" + bytes(range(256)) * 8
CHAT = {
    "items": [
        {"id": "m1", "type": "message", "role": "user", "content": ["hello"], "created_at": 1.5},
        {"id": "m2", "type": "message", "role": "assistant", "content": ["hi"], "created_at": 2.0},
    ]
}


@pytest.fixture
def server(tmp_path):
    config = FinchvoxConfig(maintenance=MaintenanceSettings(pending_upload_check_seconds=1))
    unified = UnifiedServer(data_dir=tmp_path, config=config)
    with client_for(unified, name=WORKER) as client:
        yield unified, client


@contextmanager
def extra_client(unified):
    """A signed-in client with no default credential, on a server already running.

    It is not entered as a TestClient, because the fixture's client owns the
    server's lifespan and it must start only once.
    """
    yield client_for(unified, credential=None)


def session_id(trace_id=TRACE_ID, deployment=DEPLOYMENT):
    return deployment_storage_id(deployment, trace_id)


def read_report(client, trace_id=TRACE_ID, deployment=DEPLOYMENT):
    response = client.get(f"/api/sessions/{session_id(trace_id, deployment)}/raw")
    return response.json().get("livekit_session_report") if response.status_code == 200 else None


def wait_for_report(client, trace_id=TRACE_ID):
    deadline = time.monotonic() + 5
    while (report := read_report(client, trace_id)) is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert report is not None
    return report


def wait_until_idle(unified):
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    deadline = time.monotonic() + 5
    while any(pending.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(pending.iterdir())


def audio_url(trace_id=TRACE_ID):
    return f"/api/v1/sessions/{session_id(trace_id)}/audio"


def write_span(
    unified, job_id=JOB_ID, *, trace_id=TRACE_ID, name="agent_session", deployment=DEPLOYMENT,
):
    span = Span(
        trace_id=bytes.fromhex(trace_id),
        span_id=bytes.fromhex("2222222222222222"),
        name=name,
        start_time_unix_nano=1_000_000_000,
        end_time_unix_nano=9_000_000_000,
        attributes=[
            KeyValue(key="job_id", value=AnyValue(string_value=job_id)),
            KeyValue(key="room_id", value=AnyValue(string_value="RM_1")),
        ],
    )
    request = ExportTraceServiceRequest(resource_spans=[ResourceSpans(scope_spans=[ScopeSpans(spans=[span])])])
    return unified._export_traces(request, deployment)


def header(job_id=JOB_ID, *, audio_start=None) -> bytes:
    summary = {"job_id": job_id, "room_id": "RM_1", "room": "test-room", "usage": []}
    if audio_start is not None:
        summary["audio_recording_started_at"] = audio_start
    return MetricsRecordingHeader(
        room_id="RM_1", job_id=job_id, duration=8000, session_summary=json.dumps(summary)
    ).SerializeToString()


def upload(client, *, chat=True, audio=True, header_bytes=None, headers=None, path=SDK_RECORDING):
    files = {"header": ("header.binpb", header_bytes or header(), "application/protobuf")}
    if chat:
        files["chat_history"] = ("chat_history.json", json.dumps(CHAT), "application/json")
    if audio:
        files["audio"] = ("recording.ogg", AUDIO, "audio/ogg")
    return client.post(path, files=files, headers=headers or {})


def session_report(client, report, audio=b"original"):
    """The Python integration's upload: the report as JSON plus an optional recording."""
    files = {"report": ("report.json", json.dumps(report), "application/json")}
    if audio is not None:
        files["audio"] = ("recording.ogg", audio, "audio/ogg")
    return client.post("/ingest/v1/livekit/session-report", files=files)


def test_the_report_and_recording_are_attached_to_the_matching_trace(server):
    unified, client = server
    write_span(unified)

    response = upload(client)

    assert response.status_code == 202
    report = wait_for_report(client)
    assert report["job_id"] == JOB_ID
    assert report["room"] == "test-room"
    assert [item["id"] for item in report["chat_history"]["items"]] == ["m1", "m2"]
    assert client.get(audio_url()).content == AUDIO


def test_without_transcript_or_audio_only_the_report_is_stored(server):
    unified, client = server
    write_span(unified)

    response = upload(client, chat=False, audio=False)

    assert response.status_code == 202
    report = wait_for_report(client)
    assert "chat_history" not in report
    assert client.get(audio_url()).status_code == 404


def test_redirected_replacement_keeps_the_start_until_audio_is_published(server, monkeypatch):
    unified, client = server
    write_span(unified)
    first = session_report(client, {"job_id": JOB_ID, "audio_recording_started_at": 100})
    assert first.status_code == 202
    wait_until_idle(unified)
    assert client.get(audio_url()).content == b"original"
    attempted = Event()
    retry_allowed = Event()
    publish = unified.capture.store.put

    def replace(key, staged):
        if not retry_allowed.is_set():
            attempted.set()
            raise PermissionError("recording is in use")
        publish(key, staged)

    monkeypatch.setattr(unified.capture.store, "put", replace)
    trace = f"/api/sessions/{session_id()}/trace"
    assert upload(client, header_bytes=header(audio_start=105)).status_code == 202
    assert attempted.wait(timeout=3)
    assert client.get(trace).json()["audio_start_time_unix_nano"] == 100_000_000_000
    assert client.get(audio_url()).content == b"original"

    retry_allowed.set()
    wait_until_idle(unified)
    assert client.get(audio_url()).content == AUDIO
    assert client.get(trace).json()["audio_start_time_unix_nano"] == 105_000_000_000


def test_a_recording_is_acknowledged_before_the_sdk_flushes_its_trace(server):
    unified, client = server

    response = upload(client)

    assert response.status_code == 202
    assert client.get(audio_url()).status_code == 404
    write_span(unified)
    wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO


def test_a_recording_waits_for_the_call_when_its_shutdown_trace_arrives_first(server):
    unified, client = server
    write_span(unified, trace_id=OTHER_TRACE_ID, name="session_end_upload")
    report = {"job_id": JOB_ID}
    assert unified.capture.resolve_recording(report, DEPLOYMENT) is None
    assert upload(client).status_code == 202
    write_span(unified)

    wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO
    # The recording and report belong to the conversation trace. The shutdown
    # trace's own address opens that whole call rather than holding a copy.
    with unified.capture.read() as db:
        assert db.execute("SELECT trace_id FROM recording_refs").fetchall() == [(session_id(),)]
    assert client.get(f"/api/sessions/{session_id(OTHER_TRACE_ID)}/trace").json()["spans"][0]["name"] == "agent_session"


def test_two_call_traces_with_the_same_job_are_still_ambiguous(server):
    unified, _ = server
    write_span(unified)
    write_span(unified, trace_id=OTHER_TRACE_ID)

    assert unified.capture.resolve_recording({"job_id": JOB_ID}, DEPLOYMENT) is None


def test_concurrent_python_reports_keep_ambiguous_jobs_unmatched(tmp_path):
    unified = UnifiedServer(data_dir=tmp_path)
    unique = "ab" * 16
    second_job = "AJ_other"
    write_span(unified)
    write_span(unified, trace_id=OTHER_TRACE_ID)
    write_span(unified, job_id=second_job, trace_id=unique)
    with client_for(unified, name=WORKER) as client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            ambiguous, matched = pool.map(
                lambda job: session_report(client, {"job_id": job, "room_id": "RM_1"}, audio=None),
                (JOB_ID, second_job),
            )

        # Both are saved at once. Only the job with one call trace is attached.
        assert ambiguous.status_code == matched.status_code == 202
        assert wait_for_report(client, unique)["job_id"] == second_job
        time.sleep(0.15)
        for trace_id in (TRACE_ID, OTHER_TRACE_ID):
            assert read_report(client, trace_id) is None


def test_audio_status_distinguishes_missing_pending_retrying_and_attached(server, monkeypatch):
    unified, client = server
    status = f"/api/sessions/{session_id(TRACE_ID)}/audio/status"
    assert "attachment_status" not in client.get(status).json()
    assert upload(client, header_bytes=header("AJ_unrelated")).status_code == 202
    assert "attachment_status" not in client.get(status).json()
    assert upload(client).status_code == 202

    attempted = Event()
    retry_allowed = Event()
    publish = unified.capture.store.put

    def replace(key, staged):
        if not retry_allowed.is_set():
            attempted.set()
            raise PermissionError("recording is in use")
        publish(key, staged)

    monkeypatch.setattr(unified.capture.store, "put", replace)
    write_span(unified)
    assert attempted.wait(timeout=3)
    deadline = time.monotonic() + 3
    while client.get(status).json().get("attachment_status") != "retrying":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    retry_allowed.set()
    wait_for_report(client)
    payload = client.get(status).json()
    assert (payload["finalized"], payload["format"], payload["size_bytes"]) == (True, "ogg", len(AUDIO))
    assert payload["last_modified"] > 0


def test_malformed_trace_does_not_block_attachment_to_another_call(server):
    unified, client = server
    invalid = write_span(unified, trace_id="0" * 32)
    assert invalid.partial_success.rejected_spans == 1

    assert upload(client).status_code == 202
    write_span(unified)
    wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO


def test_a_malformed_report_is_rejected_without_stopping_attachment(server):
    unified, client = server
    write_span(unified)
    response = client.post(SDK_RECORDING, files={
        "header": ("header.binpb", header(), "application/protobuf"),
        "chat_history": ("chat_history.json", '{"items":null}', "application/json"),
        "audio": ("recording.ogg", AUDIO, "audio/ogg"),
    })
    assert response.status_code == 400
    assert upload(client).status_code == 202
    assert wait_for_report(client)["job_id"] == JOB_ID
    assert client.get(audio_url()).content == AUDIO


def test_a_bad_queued_report_does_not_stop_attachment_after_restart(tmp_path):
    unified = UnifiedServer(data_dir=tmp_path)
    bad_job = "AJ_bad_report"
    bad_upload = unified.recordings.pending_dir / livekit_recording.pending_recording_key(
        deployment_storage_id(DEPLOYMENT, bad_job)
    )
    bad_upload.mkdir(parents=True)
    (bad_upload / "livekit_report.json").write_text(
        json.dumps({"job_id": bad_job, "chat_history": {"items": None}}), encoding="utf-8",
    )
    # A queued upload records its deployment; one without cannot be attributed.
    (bad_upload / "deployment").write_text(DEPLOYMENT, encoding="utf-8")
    write_span(unified, bad_job, trace_id=OTHER_TRACE_ID)
    with client_for(unified, name=WORKER) as client:
        write_span(unified)
        assert upload(client).status_code == 202
        assert wait_for_report(client)["job_id"] == JOB_ID
        assert client.get(audio_url()).content == AUDIO
        assert read_report(client, OTHER_TRACE_ID) is None
        assert not bad_upload.exists()


def test_same_room_is_not_a_match_for_a_different_job(server):
    unified, client = server
    earlier_job = "AJ_earlier"
    write_span(unified, job_id=earlier_job, trace_id=OTHER_TRACE_ID)
    assert upload(client, header_bytes=header(earlier_job, audio_start=1.5)).status_code == 202
    earlier_report = wait_for_report(client, OTHER_TRACE_ID)
    earlier_audio = client.get(audio_url(OTHER_TRACE_ID)).content

    response = upload(client, header_bytes=header(audio_start=3.0))

    assert response.status_code == 202
    time.sleep(0.15)
    assert client.get(audio_url()).status_code == 404
    assert read_report(client, OTHER_TRACE_ID) == earlier_report
    write_span(unified)
    wait_until_idle(unified)
    report = wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO
    assert report["job_id"] == JOB_ID
    assert report["audio_recording_started_at"] == 3.0
    assert client.get(audio_url(OTHER_TRACE_ID)).content == earlier_audio
    assert read_report(client, OTHER_TRACE_ID) == earlier_report


def test_staged_recording_survives_restart(tmp_path):
    with client_for(UnifiedServer(data_dir=tmp_path), name=WORKER) as client:
        assert upload(client).status_code == 202

    restarted = UnifiedServer(data_dir=tmp_path)
    write_span(restarted)
    with client_for(restarted, name=WORKER) as client:
        wait_for_report(client)


def test_duplicate_upload_does_not_consume_another_pending_slot(server):
    unified, client = server
    unified.recordings.maintenance = MaintenanceSettings(pending_upload_limit=1)
    assert upload(client).status_code == 202
    assert upload(client).status_code == 202
    assert upload(client, audio=False).status_code == 409
    assert upload(client, header_bytes=header("AJ_second")).status_code == 507
    write_span(unified)
    wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO


def test_adding_audio_to_a_pending_report_is_a_conflict(server):
    unified, client = server
    assert upload(client, audio=False).status_code == 202
    assert upload(client).status_code == 409
    write_span(unified)
    wait_for_report(client)
    assert client.get(audio_url()).status_code == 404


def test_a_duckdb_read_error_does_not_stop_the_attachment_worker(server, monkeypatch):
    unified, client = server
    resolve = unified.recordings._resolve_trace
    failed = Event()

    def unavailable_once(report, deployment):
        if not failed.is_set():
            failed.set()
            raise duckdb.IOException("simulated read failure")
        return resolve(report, deployment)

    monkeypatch.setattr(unified.recordings, "_resolve_trace", unavailable_once)
    write_span(unified)
    assert upload(client).status_code == 202
    assert failed.wait(5)
    assert wait_for_report(client)["job_id"] == JOB_ID
    assert client.get(audio_url()).content == AUDIO


def test_failed_upload_does_not_leave_a_pending_recording(server, monkeypatch):
    monkeypatch.setattr(livekit_recording, "MAX_FINAL_AUDIO_FILE_SIZE", len(AUDIO) - 1)
    unified, client = server
    assert upload(client).status_code == 413
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    assert list(pending.iterdir()) == []


def test_unmatched_upload_expires(server):
    unified, client = server
    unified.recordings.maintenance = MaintenanceSettings().model_copy(update={"pending_upload_max_age_seconds": 0})
    assert upload(client).status_code == 202
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    deadline = time.monotonic() + 3
    while any(pending.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(pending.iterdir())
    assert client.get(audio_url()).status_code == 404


def test_a_header_that_is_not_livekits_is_rejected(server):
    unified, client = server
    write_span(unified)

    response = upload(client, header_bytes=b"\xff\xff\xff not protobuf")

    assert response.status_code == 400


def test_no_credential_is_stored_with_the_report(tmp_path):
    unified = UnifiedServer(data_dir=tmp_path)
    token = upload_token(unified, WORKER)
    write_span(unified)
    with client_for(unified, name=WORKER) as client:
        # The bearer credential, then the SDK's own request: its LiveKit JWT in the
        # header and the credential in the path.
        assert upload(client).status_code == 202
        wait_until_idle(unified)
        assert upload(
            client, path=urlsplit(livekit_url(unified)).path + "/observability/recordings/v0",
            headers={"Authorization": SDK_JWT},
        ).status_code == 202
        stored = json.dumps(wait_for_report(client))
        assert token not in stored and "do-not-store-me" not in stored
    for path in tmp_path.glob("finchvox.duckdb*"):
        assert token.encode() not in path.read_bytes()
        assert b"do-not-store-me" not in path.read_bytes()


def test_the_sdk_path_credential_is_accepted_on_the_recording_route(server):
    unified, client = server
    write_span(unified)

    response = upload(
        client, path=urlsplit(livekit_url(unified)).path + "/observability/recordings/v0",
        headers={"Authorization": SDK_JWT},
    )

    assert response.status_code == 202
    wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO


@pytest.mark.parametrize("token", ["not-a-credential", ""])
def test_a_wrong_or_missing_path_token_is_refused_before_the_body_is_read(server, token):
    unified, _ = server
    with extra_client(unified) as client:
        # Not a protobuf header: reading it would be a 400.
        response = upload(
            client, header_bytes=b"\xff\xff\xff not protobuf", headers={"Authorization": SDK_JWT},
            path=f"/ingest/livekit/{token}/observability/recordings/v0",
        )

    assert response.status_code == 401
    assert not any((unified.data_dir / livekit_recording.PENDING_DIRECTORY).glob("*"))


def test_the_sdks_own_livekit_header_is_not_a_finchvox_credential(server):
    unified, _ = server
    write_span(unified)
    with extra_client(unified) as client:
        response = upload(client, headers={"Authorization": SDK_JWT})

        assert response.status_code == 401
        time.sleep(0.15)
        assert read_report(client) is None
        assert client.get(audio_url()).status_code == 404


def test_the_old_bare_recording_route_is_gone(server):
    _, client = server

    assert upload(client, path="/observability/recordings/v0").status_code == 404


def test_a_session_report_joins_the_same_pending_queue(server):
    unified, client = server
    report = {"job_id": JOB_ID, "room_id": "RM_1", "room": "test-room", "chat_history": CHAT}

    assert session_report(client, report, audio=AUDIO).status_code == 202
    # The SDK's recording upload for the same job is the same pending entry.
    assert upload(client).status_code == 409
    write_span(unified)

    assert wait_for_report(client)["room"] == "test-room"
    assert client.get(audio_url()).content == AUDIO


def test_a_session_report_needs_a_credential(server):
    unified, _ = server
    with extra_client(unified) as client:
        response = session_report(client, {"job_id": JOB_ID})

    assert response.status_code == 401


def test_a_recording_never_attaches_to_another_deployments_call(server):
    unified, client = server
    other = "other-worker"
    write_span(unified, deployment=deployment_key(other))

    # The same job ID from test-worker has no call of its own to attach to.
    assert upload(client).status_code == 202
    time.sleep(0.15)
    assert read_report(client) is None
    assert read_report(client, deployment=deployment_key(other)) is None
    assert any((unified.data_dir / livekit_recording.PENDING_DIRECTORY).iterdir())

    write_span(unified)
    wait_for_report(client)
    assert client.get(audio_url()).content == AUDIO
    assert read_report(client, deployment=deployment_key(other)) is None
