"""The recording upload LiveKit sends at session end when LIVEKIT_OBSERVABILITY_URL
points at Finchvox: a protobuf header holding the session report, the chat history,
and the audio."""

import asyncio
import json
import time
from threading import Event

import httpx2
import pytest
from fastapi.testclient import TestClient
from livekit.protocol.metrics import MetricsRecordingHeader
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from finchvox.collector import livekit_recording, livekit_reports
from finchvox.collector.config import get_session_dir
from finchvox.collector.livekit_reports import resolve_livekit_trace_id
from finchvox.server import UnifiedServer

TRACE_ID = "0123456789abcdef0123456789abcdef"
OTHER_TRACE_ID = "fedcba9876543210fedcba9876543210"
JOB_ID = "AJ_recording"
AUDIO = b"OggS" + bytes(range(256)) * 8
CHAT = {
    "items": [
        {"id": "m1", "type": "message", "role": "user", "content": ["hello"], "created_at": 1.5},
        {"id": "m2", "type": "message", "role": "assistant", "content": ["hi"], "created_at": 2.0},
    ]
}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(livekit_recording, "PENDING_CHECK_SECONDS", 0.05)
    unified = UnifiedServer(data_dir=tmp_path)
    with TestClient(unified.app) as client:
        yield unified, client, get_session_dir(tmp_path, TRACE_ID)


def wait_for(path):
    deadline = time.monotonic() + 3
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists()
    return path


def write_span(unified, job_id=JOB_ID, *, trace_id=TRACE_ID, name="agent_session"):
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
    unified.span_writer.write_span(span, ResourceSpans(), ScopeSpans())


def header(job_id=JOB_ID, *, audio_start=None) -> bytes:
    summary = {"job_id": job_id, "room_id": "RM_1", "room": "test-room", "usage": []}
    if audio_start is not None:
        summary["audio_recording_started_at"] = audio_start
    return MetricsRecordingHeader(
        room_id="RM_1", job_id=job_id, duration=8000, session_summary=json.dumps(summary)
    ).SerializeToString()


def upload(client, *, chat=True, audio=True, header_bytes=None, headers=None):
    files = {"header": ("header.binpb", header_bytes or header(), "application/protobuf")}
    if chat:
        files["chat_history"] = ("chat_history.json", json.dumps(CHAT), "application/json")
    if audio:
        files["audio"] = ("recording.ogg", AUDIO, "audio/ogg")
    return client.post("/observability/recordings/v0", files=files, headers=headers or {})


def test_the_report_and_recording_are_attached_to_the_matching_trace(server):
    unified, client, session_dir = server
    write_span(unified)

    response = upload(client)

    assert response.status_code == 202
    report = json.loads(wait_for(session_dir / "livekit_report.json").read_text())
    assert report["job_id"] == JOB_ID
    assert report["room"] == "test-room"
    assert [item["id"] for item in report["chat_history"]["items"]] == ["m1", "m2"]
    assert (session_dir / "audio.ogg").read_bytes() == AUDIO


def test_without_transcript_or_audio_only_the_report_is_stored(server):
    unified, client, session_dir = server
    write_span(unified)

    response = upload(client, chat=False, audio=False)

    assert response.status_code == 202
    report = json.loads(wait_for(session_dir / "livekit_report.json").read_text())
    assert "chat_history" not in report
    assert not (session_dir / "audio.ogg").exists()


def test_redirected_replacement_keeps_the_start_until_audio_is_published(server, monkeypatch):
    unified, client, session_dir = server
    write_span(unified)
    (session_dir / "audio.ogg").write_bytes(b"original")
    (session_dir / "livekit_report.json").write_text(
        json.dumps({"audio_recording_started_at": 100}), encoding="utf-8"
    )
    attempted = Event()
    retry_allowed = Event()
    publish = unified.audio_handler._publish_recording

    def replace(staged, destination):
        if not retry_allowed.is_set():
            attempted.set()
            raise PermissionError("recording is in use")
        publish(staged, destination)

    monkeypatch.setattr(type(unified.audio_handler), "_publish_recording", staticmethod(replace))
    trace = f"/api/sessions/{TRACE_ID}/trace"
    assert upload(client, header_bytes=header(audio_start=105)).status_code == 202
    assert attempted.wait(timeout=3)
    assert client.get(trace).json()["audio_start_time_unix_nano"] == 100_000_000_000
    assert (session_dir / "audio.ogg").read_bytes() == b"original"

    retry_allowed.set()
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    deadline = time.monotonic() + 3
    while any(pending.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(pending.iterdir())
    assert (session_dir / "audio.ogg").read_bytes() == AUDIO
    assert client.get(trace).json()["audio_start_time_unix_nano"] == 105_000_000_000


def test_a_recording_is_acknowledged_before_the_sdk_flushes_its_trace(server):
    unified, client, session_dir = server

    response = upload(client)

    assert response.status_code == 202
    assert not session_dir.exists()
    write_span(unified)
    wait_for(session_dir / "livekit_report.json")
    assert (session_dir / "audio.ogg").read_bytes() == AUDIO


def test_a_recording_waits_for_the_call_when_its_shutdown_trace_arrives_first(server):
    unified, client, session_dir = server
    write_span(unified, trace_id=OTHER_TRACE_ID, name="session_end_upload")
    shutdown = get_session_dir(unified.data_dir, OTHER_TRACE_ID)
    report = {"job_id": JOB_ID}
    assert resolve_livekit_trace_id(unified.data_dir, report, exact_job=True) is None
    assert upload(client).status_code == 202
    write_span(unified)

    wait_for(session_dir / "livekit_report.json")
    assert (session_dir / "audio.ogg").read_bytes() == AUDIO
    assert not (shutdown / "livekit_report.json").exists()
    assert not (shutdown / "audio.ogg").exists()


def test_two_call_traces_with_the_same_job_are_still_ambiguous(server):
    unified, _, _ = server
    write_span(unified)
    write_span(unified, trace_id=OTHER_TRACE_ID)

    assert resolve_livekit_trace_id(unified.data_dir, {"job_id": JOB_ID}, exact_job=True) is None


@pytest.mark.asyncio
async def test_concurrent_python_reports_share_one_scan_and_keep_ambiguous_jobs_unmatched(
    tmp_path, monkeypatch,
):
    unified = UnifiedServer(data_dir=tmp_path)
    unique = "ab" * 16
    second_job = "AJ_other"
    write_span(unified)
    write_span(unified, trace_id=OTHER_TRACE_ID)
    write_span(unified, job_id=second_job, trace_id=unique)
    trace = get_session_dir(tmp_path, unique) / f"trace_{unique}.jsonl"
    trace.write_text(trace.read_text(encoding="utf-8").replace('"job_id"', r'"\u006aob_id"'),
                     encoding="utf-8")

    scanned = []
    resolve_jobs = livekit_reports._resolve_jobs

    def count_scan(data_dir, jobs, **options):
        scanned.append(jobs)
        return resolve_jobs(data_dir, jobs, **options)

    monkeypatch.setattr(livekit_reports, "_BATCH_SECONDS", 0)
    monkeypatch.setattr(livekit_reports, "_resolve_jobs", count_scan)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=unified.app), base_url="http://test",
    ) as client:
        path = "/collector/livekit/report"
        ambiguous, matched = await asyncio.gather(
            client.post(path, json={"job_id": JOB_ID, "room_id": "RM_1"}),
            client.post(path, json={"jobId": second_job, "room_id": "RM_1"}),
        )

    assert scanned == [{JOB_ID, second_job}]
    assert ambiguous.status_code == 404
    assert matched.status_code == 201 and matched.json()["trace_id"] == unique
    for trace_id in (TRACE_ID, OTHER_TRACE_ID):
        assert not (get_session_dir(tmp_path, trace_id) / "livekit_report.json").exists()


def test_audio_status_distinguishes_missing_pending_retrying_and_attached(server, monkeypatch):
    unified, client, session_dir = server
    write_span(unified)
    write_span(unified, trace_id=OTHER_TRACE_ID)
    status = f"/api/sessions/{TRACE_ID}/audio/status"
    assert "attachment_status" not in client.get(status).json()
    assert upload(client, header_bytes=header("AJ_unrelated")).status_code == 202
    assert "attachment_status" not in client.get(status).json()
    assert upload(client).status_code == 202
    assert client.get(status).json()["attachment_status"] == "pending"

    attempted = Event()
    retry_allowed = Event()
    publish = unified.audio_handler._publish_recording

    def replace(staged, destination):
        if not retry_allowed.is_set():
            attempted.set()
            raise PermissionError("recording is in use")
        publish(staged, destination)

    monkeypatch.setattr(type(unified.audio_handler), "_publish_recording", staticmethod(replace))
    assert client.delete(f"/api/sessions/{OTHER_TRACE_ID}").status_code == 204
    assert attempted.wait(timeout=3)
    deadline = time.monotonic() + 3
    while client.get(status).json().get("attachment_status") != "retrying":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    retry_allowed.set()
    wait_for(session_dir / "livekit_report.json")
    assert client.get(status).json() == {
        "finalized": True,
        "format": "ogg",
        "size_bytes": len(AUDIO),
        "last_modified": (session_dir / "audio.ogg").stat().st_mtime,
    }


def test_malformed_trace_does_not_block_attachment_to_another_call(server):
    unified, client, session_dir = server
    damaged = get_session_dir(unified.data_dir, OTHER_TRACE_ID)
    damaged.mkdir(parents=True)
    (damaged / f"trace_{OTHER_TRACE_ID}.jsonl").write_text(
        json.dumps({"name": "agent_session", "attributes": [7]}) + "\n",
        encoding="utf-8",
    )

    assert upload(client).status_code == 202
    write_span(unified)
    assert wait_for(session_dir / "audio.ogg").read_bytes() == AUDIO


def test_same_room_is_not_a_match_for_a_different_job(server):
    unified, client, session_dir = server
    earlier_job = "AJ_earlier"
    write_span(unified, job_id=earlier_job, trace_id=OTHER_TRACE_ID)
    earlier_dir = get_session_dir(unified.data_dir, OTHER_TRACE_ID)
    assert upload(client, header_bytes=header(earlier_job, audio_start=1.5)).status_code == 202
    earlier_audio = wait_for(earlier_dir / "audio.ogg").read_bytes()
    earlier_report = (earlier_dir / "livekit_report.json").read_bytes()

    response = upload(client, header_bytes=header(audio_start=3.0))

    assert response.status_code == 202
    time.sleep(0.15)
    assert not session_dir.exists()
    assert (earlier_dir / "livekit_report.json").read_bytes() == earlier_report
    write_span(unified)
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    deadline = time.monotonic() + 3
    while any(pending.iterdir()):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert wait_for(session_dir / "audio.ogg").read_bytes() == AUDIO
    report = json.loads((session_dir / "livekit_report.json").read_bytes())
    assert report["job_id"] == JOB_ID
    assert report["audio_recording_started_at"] == 3.0
    assert (earlier_dir / "audio.ogg").read_bytes() == earlier_audio
    assert (earlier_dir / "livekit_report.json").read_bytes() == earlier_report


def test_staged_recording_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(livekit_recording, "PENDING_CHECK_SECONDS", 0.05)
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        assert upload(client).status_code == 202

    restarted = UnifiedServer(data_dir=tmp_path)
    write_span(restarted)
    with TestClient(restarted.app):
        wait_for(get_session_dir(tmp_path, TRACE_ID) / "livekit_report.json")


def test_duplicate_upload_does_not_consume_another_pending_slot(server, monkeypatch):
    monkeypatch.setattr(livekit_recording, "PENDING_MAX_RECORDINGS", 1)
    unified, client, session_dir = server
    assert upload(client).status_code == 202
    assert upload(client, audio=False).status_code == 202
    assert upload(client, header_bytes=header("AJ_second")).status_code == 507
    write_span(unified)
    wait_for(session_dir / "livekit_report.json")
    assert (session_dir / "audio.ogg").read_bytes() == AUDIO


def test_failed_upload_does_not_leave_a_pending_recording(server, monkeypatch):
    monkeypatch.setattr(livekit_recording, "MAX_FINAL_AUDIO_FILE_SIZE", len(AUDIO) - 1)
    unified, client, _ = server
    assert upload(client).status_code == 413
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    assert list(pending.iterdir()) == []


def test_unmatched_upload_expires(server, monkeypatch):
    monkeypatch.setattr(livekit_recording, "PENDING_MAX_AGE_SECONDS", 0)
    unified, client, session_dir = server
    assert upload(client).status_code == 202
    pending = unified.data_dir / livekit_recording.PENDING_DIRECTORY
    deadline = time.monotonic() + 3
    while any(pending.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(pending.iterdir())
    assert not session_dir.exists()


def test_a_header_that_is_not_livekits_is_rejected(server):
    unified, client, _ = server
    write_span(unified)

    response = upload(client, header_bytes=b"\xff\xff\xff not protobuf")

    assert response.status_code == 400


def test_the_upload_token_is_never_stored(server):
    unified, client, session_dir = server
    write_span(unified)

    upload(client, headers={"Authorization": "Bearer abc.do-not-store-me.xyz"})
    wait_for(session_dir / "livekit_report.json")

    stored = "".join(
        p.read_text(errors="ignore") for p in session_dir.iterdir() if p.is_file()
    )
    assert "do-not-store-me" not in stored
