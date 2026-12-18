import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

from finchvox.call_catalog import deployment_storage_id
from finchvox.collector import ingest_routes, livekit_recording
from finchvox.server import UnifiedServer
from tests.auth_helpers import audio_url, client_for

# Every upload below comes from the default test credential, so its calls are
# stored under this deployment and its trace IDs are namespaced by it.
DEPLOYMENT = "upload:test-worker"


def stored(trace_id: str, deployment: str = DEPLOYMENT) -> str:
    """The session ID Finchvox shows for a trace ID the SDK sent."""
    return deployment_storage_id(deployment, trace_id)


def session(trace_id: str, deployment: str = DEPLOYMENT) -> str:
    return f"/api/sessions/{stored(trace_id, deployment)}"


@pytest.fixture
def livekit_collector(tmp_path: Path):
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        yield client


def _write_trace_with_livekit_identity(client, trace_id: str, **identity):
    request = ExportTraceServiceRequest()
    request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=bytes.fromhex(trace_id), span_id=b"\x01" * 8, name="agent_session",
        start_time_unix_nano=1, end_time_unix_nano=2,
        attributes=[KeyValue(key=key, value=AnyValue(string_value=value)) for key, value in identity.items()],
    )
    response = client.post(
        "/ingest/otlp/v1/traces", content=request.SerializeToString(),
        headers={"Content-Type": "application/x-protobuf"},
    )
    assert response.status_code == 200 and response.content == b""


def _upload_report(client, report, audio: bytes | None = None, filename: str = "call.wav"):
    files = {"report": ("report.json", json.dumps(report), "application/json")}
    if audio is not None:
        files["audio"] = (filename, audio, "application/octet-stream")
    return client.post("/ingest/v1/livekit/session-report", files=files)


def _put_recording(client, trace_id: str, filename: str, data: bytes):
    return client.put(
        f"/ingest/v1/calls/{trace_id}/recording",
        files={"audio": (filename, data, "application/octet-stream")},
    )


def _report_of(client, trace_id: str, deployment: str = DEPLOYMENT):
    response = client.get(f"{session(trace_id, deployment)}/raw")
    return response.json().get("livekit_session_report") if response.status_code == 200 else None


def _wait_for_report(client, trace_id: str, expected=None, deployment: str = DEPLOYMENT):
    """A report is attached in the background once its job's traces have arrived."""
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        report = _report_of(client, trace_id, deployment)
        if report is not None and (expected is None or report == expected):
            return report
        time.sleep(0.02)
    pytest.fail(f"Report was not attached to {trace_id}: {_report_of(client, trace_id, deployment)!r}")


def _pending_uploads(client):
    pending = client.server.recordings.pending_dir
    return [] if not pending.exists() else [path for path in pending.iterdir() if not path.name.startswith(".")]


def test_livekit_report_is_saved_with_session(livekit_collector):
    client = livekit_collector
    trace_id = "0123456789abcdef0123456789abcdef"
    report = {"job_id": "AJ_saved", "room_name": "local-room", "events": [{"type": "handoff"}]}

    response = _upload_report(client, report)

    assert response.status_code == 202
    assert len(_pending_uploads(client)) == 1
    _write_trace_with_livekit_identity(client, trace_id, job_id="AJ_saved")
    assert _wait_for_report(client, trace_id) == report
    assert _pending_uploads(client) == []


def test_livekit_audio_accepts_supported_finalized_recording(livekit_collector):
    client = livekit_collector
    trace_id = "abcdef0123456789abcdef0123456789"
    audio = b"webm" + (b"\x00" * 128)
    _write_trace_with_livekit_identity(client, trace_id)

    response = _put_recording(client, trace_id, "session.webm", audio)

    assert response.status_code == 204
    assert response.content == b""
    assert client.get(audio_url(session(trace_id))).content == audio
    assert client.get(f"{session(trace_id)}/audio/status").json()["finalized"]


def test_livekit_collector_rejects_bad_trace_id(livekit_collector):
    client = livekit_collector
    metadata = json.dumps({"timestamp": "2026-01-01T00:00:00", "sample_rate": 16000, "num_channels": 1})

    recording = _put_recording(client, "not-a-trace", "session.wav", b"audio")
    environment = client.put("/ingest/v1/calls/not-a-trace/environment", json={})
    part = client.put(
        "/ingest/v1/calls/not-a-trace/recording/parts/0",
        files={"audio": ("part.wav", b"audio", "audio/wav")}, data={"metadata": metadata},
    )
    complete = client.post("/ingest/v1/calls/not-a-trace/recording/complete")
    # A report names its call by LiveKit job, so a report with none cannot be matched.
    report = _upload_report(client, {})

    assert recording.status_code == environment.status_code == part.status_code == 400
    assert complete.status_code == report.status_code == 400
    assert _pending_uploads(client) == []


def test_livekit_collector_rejects_unsupported_audio(livekit_collector):
    client = livekit_collector
    trace_id = "0123456789abcdef0123456789abcdef"

    direct = _put_recording(client, trace_id, "session.exe", b"nope")
    queued = _upload_report(client, {"job_id": "AJ_exe"}, b"nope", filename="session.exe")

    assert direct.status_code == 415
    assert queued.status_code == 415
    assert _pending_uploads(client) == []


def test_livekit_audio_enforces_final_recording_limit_and_cleans_partial_file(
    tmp_path, monkeypatch
):
    trace_id = "fedcba9876543210fedcba9876543210"
    monkeypatch.setattr(ingest_routes, "MAX_FINAL_AUDIO_FILE_SIZE", 4)
    monkeypatch.setattr(livekit_recording, "MAX_FINAL_AUDIO_FILE_SIZE", 4)
    server = UnifiedServer(data_dir=tmp_path)

    with client_for(server) as client:
        direct = _put_recording(client, trace_id, "session.webm", b"12345")
        queued = _upload_report(client, {"job_id": "AJ_big"}, b"12345", filename="session.webm")

        assert direct.status_code == 413
        assert queued.status_code == 413
        assert client.get(audio_url(session(trace_id))).status_code == 404
        assert not list(server.capture.staging_dir.glob("*"))
        assert _pending_uploads(client) == []


class TestAudioBodyLimits:
    """Oversized audio must be refused while arriving, before it reaches temp storage."""

    TRACE_ID = "fedcba9876543210fedcba9876543210"
    METADATA = json.dumps(
        {
            "timestamp": "2026-01-01T00:00:00",
            "sample_rate": 16000,
            "num_channels": 1,
        }
    )

    @pytest.fixture
    def limited_collector(self, tmp_path: Path, monkeypatch):
        # Limits are read when the routes are registered, so patch them first.
        monkeypatch.setattr(ingest_routes, "MAX_AUDIO_FILE_SIZE", 10)
        monkeypatch.setattr(ingest_routes, "MAX_FINAL_AUDIO_FILE_SIZE", 10)
        monkeypatch.setattr(ingest_routes, "UPLOAD_BODY_MARGIN_BYTES", 1024)
        with client_for(UnifiedServer(data_dir=tmp_path)) as client:
            yield client

    def _final_url(self):
        return f"/ingest/v1/calls/{self.TRACE_ID}/recording"

    def _part_url(self):
        return f"/ingest/v1/calls/{self.TRACE_ID}/recording/parts/0"

    def _saved_parts(self, client):
        directory = client.server.audio_handler.get_session_audio_dir(stored(self.TRACE_ID))
        return list(directory.glob("chunk_*.wav")) if directory.exists() else []

    def test_oversized_final_recording_is_refused_on_arrival(self, limited_collector):
        client = limited_collector

        response = client.put(
            self._final_url(),
            files={"audio": ("session.webm", b"x" * 5000, "audio/webm")},
        )

        assert response.status_code == 413
        # This wording comes from the body limit, not the route's later file check.
        assert response.text == "Content Too Large"
        assert client.get(audio_url(session(self.TRACE_ID))).status_code == 404

    def test_oversized_part_is_refused_on_arrival(self, limited_collector):
        client = limited_collector

        response = client.put(
            self._part_url(),
            files={"audio": ("chunk.wav", b"x" * 5000, "audio/wav")},
            data={"metadata": self.METADATA},
        )

        assert response.status_code == 413
        assert response.text == "Content Too Large"
        assert self._saved_parts(client) == []

    @pytest.mark.parametrize("url_name", ["_final_url", "_part_url"])
    def test_oversized_upload_without_content_length_is_refused(
        self, limited_collector, url_name
    ):
        client = limited_collector
        boundary = "finchvoxtestboundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="audio"; filename="a.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode() + b"x" * 5000 + f"\r\n--{boundary}--\r\n".encode()

        def body_chunks():
            yield body

        response = client.put(
            getattr(self, url_name)(),
            content=body_chunks(),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )

        assert response.status_code == 413
        assert self._saved_parts(client) == []

    def test_file_just_over_its_limit_still_gets_the_precise_error(
        self, limited_collector
    ):
        client = limited_collector

        final = client.put(
            self._final_url(),
            files={"audio": ("session.webm", b"x" * 11, "audio/webm")},
        )
        part = client.put(
            self._part_url(),
            files={"audio": ("chunk.wav", b"x" * 11, "audio/wav")},
            data={"metadata": self.METADATA},
        )

        assert final.status_code == 413
        assert "exceeds" in final.json()["detail"]
        assert part.status_code == 413
        assert "larger than" in part.json()["detail"]
        assert self._saved_parts(client) == []

    def test_file_exactly_at_its_limit_is_accepted(self, limited_collector):
        client = limited_collector

        final = client.put(
            self._final_url(),
            files={"audio": ("session.webm", b"x" * 10, "audio/webm")},
        )
        part = client.put(
            self._part_url(),
            files={"audio": ("chunk.wav", b"x" * 10, "audio/wav")},
            data={"metadata": self.METADATA},
        )

        assert final.status_code == 204
        assert part.status_code == 204
        assert len(self._saved_parts(client)) == 1

    def test_body_limit_does_not_affect_other_collector_routes(
        self, limited_collector
    ):
        client = limited_collector

        response = _upload_report(client, {"job_id": "AJ_wide", "note": "x" * 5000})

        assert response.status_code == 202


class TestRecordingReplacement:
    """A recording is replaced only once its new copy is complete."""

    TRACE_ID = "0123456789abcdef0123456789abcdef"
    JOB_ID = "AJ_replacement"

    @pytest.fixture
    def collector(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(ingest_routes, "MAX_FINAL_AUDIO_FILE_SIZE", 10)
        with client_for(UnifiedServer(data_dir=tmp_path)) as client:
            _write_trace_with_livekit_identity(client, self.TRACE_ID, job_id=self.JOB_ID)
            yield client

    def _audio_url(self):
        return audio_url(session(self.TRACE_ID))

    def _upload(self, client, filename: str, data: bytes):
        return _put_recording(client, self.TRACE_ID, filename, data)

    def _report(self, start: float) -> dict:
        return {"job_id": self.JOB_ID, "audio_recording_started_at": start}

    def test_upload_replaces_the_previous_recording(self, collector):
        client = collector

        assert self._upload(client, "a.ogg", b"first").status_code == 204
        assert self._upload(client, "b.ogg", b"second").status_code == 204

        assert client.get(self._audio_url()).content == b"second"

    def test_failed_upload_keeps_the_previous_recording(self, collector):
        client = collector
        self._upload(client, "a.ogg", b"original")

        response = self._upload(client, "b.ogg", b"x" * 11)

        assert response.status_code == 413
        assert client.get(self._audio_url()).content == b"original"

    def test_playback_start_changes_only_when_replacement_audio_is_published(self, collector):
        client = collector
        trace = f"{session(self.TRACE_ID)}/trace"

        first, second = self._report(1_790_000_000), self._report(1_790_000_005)
        assert _upload_report(client, first).status_code == 202
        _wait_for_report(client, self.TRACE_ID, first)
        assert self._upload(client, "old.ogg", b"original").status_code == 204
        assert _upload_report(client, second).status_code == 202
        _wait_for_report(client, self.TRACE_ID, second)
        assert self._upload(client, "new.ogg", b"x" * 11).status_code == 413
        assert client.get(trace).json()["audio_start_time_unix_nano"] == 1_790_000_000_000_000_000
        assert client.get(self._audio_url()).content == b"original"

        archive = client.get(f"{session(self.TRACE_ID)}/download")
        assert archive.status_code == 200
        restored = client.post(
            "/api/sessions/upload", files={"file": ("session.zip", archive.content, "application/zip")}
        )
        assert restored.status_code == 200
        assert client.get(trace).json()["audio_start_time_unix_nano"] == 1_790_000_000_000_000_000

        assert self._upload(client, "new.ogg", b"new").status_code == 204
        assert client.get(trace).json()["audio_start_time_unix_nano"] == 1_790_000_005_000_000_000
        assert client.get(self._audio_url()).content == b"new"

    def test_new_format_replaces_a_recording_in_another_format(self, collector):
        client = collector
        self._upload(client, "a.webm", b"webm")

        response = self._upload(client, "b.ogg", b"ogg")

        assert response.status_code == 204
        playback = client.get(self._audio_url())
        assert playback.content == b"ogg"
        assert playback.headers["content-type"] == "audio/ogg"

    def test_concurrent_uploads_leave_one_complete_recording(self, collector):
        first, second = b"A" * 10, b"B" * 10
        with ThreadPoolExecutor(max_workers=2) as pool:
            uploads = [pool.submit(self._upload, collector, "a.ogg", data) for data in (first, second)]
            assert all(upload.result(timeout=8).status_code == 204 for upload in uploads)
        assert collector.get(self._audio_url()).content in (first, second)


_JSON_TRACE_ID = "fedcba9876543210fedcba9876543210"
_BOUNDARY = "finchvoxtestboundary"


def _put_environment(client, body: bytes, *, streamed: bool = False):
    def body_chunks():
        yield body

    return client.put(
        f"/ingest/v1/calls/{_JSON_TRACE_ID}/environment",
        content=body_chunks() if streamed else body,
        headers={"Content-Type": "application/json"},
    )


def _post_session_report(client, body: bytes, *, streamed: bool = False):
    payload = (
        f"--{_BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="report"; filename="report.json"\r\n'
        "Content-Type: application/json\r\n\r\n"
    ).encode() + body + f"\r\n--{_BOUNDARY}--\r\n".encode()

    def body_chunks():
        yield payload

    return client.post(
        "/ingest/v1/livekit/session-report",
        content=body_chunks() if streamed else payload,
        headers={"Content-Type": f"multipart/form-data; boundary={_BOUNDARY}"},
    )


# Each JSON route with the answer it gives for an oversized body and the
# wording it uses for a body that is not JSON. The environment route refuses an
# oversized body as it arrives; the session report is one part of a form that
# may also carry audio, so its own part is checked as it is read. Both are 413.
JSON_ROUTES = [
    pytest.param(_put_environment, 413, "Invalid JSON", id="environment"),
    pytest.param(_post_session_report, 413, "report is not valid JSON", id="session-report"),
]


class TestJsonBodyLimits:
    """JSON routes read the whole body into memory, so its size must be limited."""

    TRACE_ID = _JSON_TRACE_ID

    @pytest.fixture
    def limited_client(self, tmp_path: Path, monkeypatch):
        # Limits are read when the routes are registered, so patch them first.
        monkeypatch.setattr(ingest_routes, "MAX_JSON_BODY_BYTES", 1024)
        monkeypatch.setattr(livekit_recording, "MAX_JSON_BODY_BYTES", 1024)
        with client_for(UnifiedServer(data_dir=tmp_path)) as client:
            yield client

    @pytest.mark.parametrize(("send", "oversized_status", "invalid_detail"), JSON_ROUTES)
    def test_oversized_body_is_refused(self, limited_client, send, oversized_status, invalid_detail):
        response = send(limited_client, json.dumps({"note": "x" * 5000}).encode())

        assert response.status_code == oversized_status
        assert _pending_uploads(limited_client) == []

    @pytest.mark.parametrize(("send", "oversized_status", "invalid_detail"), JSON_ROUTES)
    def test_oversized_body_without_content_length_is_refused(
        self, limited_client, send, oversized_status, invalid_detail
    ):
        response = send(limited_client, json.dumps({"note": "x" * 5000}).encode(), streamed=True)

        assert response.status_code == oversized_status
        assert _pending_uploads(limited_client) == []

    @pytest.mark.parametrize(("send", "oversized_status", "invalid_detail"), JSON_ROUTES)
    def test_invalid_json_within_the_limit_is_still_a_400(
        self, limited_client, send, oversized_status, invalid_detail
    ):
        for body in (b"not json", b"\x81\xff"):
            response = send(limited_client, body)

            assert response.status_code == 400
            assert response.json()["detail"] == invalid_detail
        assert _pending_uploads(limited_client) == []

    @pytest.mark.parametrize(("send", "oversized_status", "invalid_detail"), JSON_ROUTES)
    def test_deeply_nested_json_is_a_400(
        self, tmp_path, send, oversized_status, invalid_detail
    ):
        with client_for(UnifiedServer(data_dir=tmp_path)) as client:
            response = send(client, b"[" * 200_000)

            assert response.status_code == 400
            assert _pending_uploads(client) == []

    def test_body_within_the_limit_is_stored(self, limited_client):
        report = {"job_id": "AJ_small", "note": "small"}

        response = _upload_report(limited_client, report)

        assert response.status_code == 202
        _write_trace_with_livekit_identity(limited_client, self.TRACE_ID, job_id="AJ_small")
        assert _wait_for_report(limited_client, self.TRACE_ID) == report

    def test_environment_within_the_limit_is_stored(self, limited_client):
        _write_trace_with_livekit_identity(limited_client, self.TRACE_ID)

        response = limited_client.put(
            f"/ingest/v1/calls/{self.TRACE_ID}/environment", json={"note": "small"},
        )

        assert response.status_code == 204
        assert limited_client.get(f"{session(self.TRACE_ID)}/environment").json() == {"note": "small"}


def test_livekit_report_can_resolve_trace_from_job_id(livekit_collector):
    client = livekit_collector
    trace_id = "11111111111111111111111111111111"
    _write_trace_with_livekit_identity(
        client,
        trace_id,
        **{"lk.job_id": "AJ_local_123", "lk.room_sid": "RM_local_123"},
    )
    report = {
        "job_id": "AJ_local_123",
        "room_id": "RM_local_123",
        "room": "local-room",
        "events": [],
    }

    response = _upload_report(client, report)

    assert response.status_code == 202
    assert _wait_for_report(client, trace_id) == report


def test_livekit_report_can_resolve_trace_from_current_bare_context_ids(livekit_collector):
    client = livekit_collector
    trace_id = "33333333333333333333333333333333"
    _write_trace_with_livekit_identity(
        client,
        trace_id,
        job_id="AJ_current_123",
        room_id="RM_current_123",
    )
    report = {
        "job_id": "AJ_current_123",
        "room_id": "RM_current_123",
        "room": "current-room",
        "events": [],
    }

    response = _upload_report(client, report)

    assert response.status_code == 202
    assert _wait_for_report(client, trace_id) == report


def test_livekit_report_requires_a_job_id(livekit_collector):
    client = livekit_collector
    trace_id = "22222222222222222222222222222222"
    _write_trace_with_livekit_identity(
        client,
        trace_id,
        **{"lk.pii.room_name": "room-by-name"},
    )

    response = _upload_report(client, {"room": "room-by-name", "events": []})

    assert response.status_code == 400
    assert "job ID" in response.json()["detail"]
    assert _pending_uploads(client) == []
    assert _report_of(client, trace_id) is None


def test_livekit_report_for_an_unknown_job_waits_for_its_traces(livekit_collector):
    client = livekit_collector
    trace_id = "66666666666666666666666666666666"
    report = {"job_id": "AJ_later", "room_id": "RM_later"}

    response = _upload_report(client, report)

    # The report is kept, not refused: LiveKit sends it before its last spans.
    assert response.status_code == 202
    assert len(_pending_uploads(client)) == 1
    assert client.get(f"{session(trace_id)}/raw").status_code == 404
    assert client.server.capture.resolve_recording(report, DEPLOYMENT) is None

    _write_trace_with_livekit_identity(client, trace_id, job_id="AJ_later", room_id="RM_later")

    assert _wait_for_report(client, trace_id) == report


def test_livekit_report_does_not_attach_to_an_older_job_in_the_same_room(livekit_collector):
    client = livekit_collector
    previous_trace = "4" * 32
    _write_trace_with_livekit_identity(client, previous_trace, job_id="AJ_old", room_id="RM_1")
    report = {"job_id": "AJ_new", "room_id": "RM_1"}

    assert _upload_report(client, report).status_code == 202
    assert len(_pending_uploads(client)) == 1
    assert client.server.capture.resolve_recording(report, DEPLOYMENT) is None
    assert _report_of(client, previous_trace) is None

    matching_trace = "5" * 32
    _write_trace_with_livekit_identity(client, matching_trace, job_id="AJ_new", room_id="RM_1")
    assert _wait_for_report(client, matching_trace) == report
    assert client.server.capture.resolve_recording(report, DEPLOYMENT) == stored(matching_trace)
    assert _report_of(client, previous_trace) is None


def test_two_deployments_with_the_same_trace_and_job_ids_stay_separate(tmp_path):
    trace_id = "7" * 32
    job_id = "AJ_shared_name"
    server = UnifiedServer(data_dir=tmp_path)
    workers = {}

    with client_for(server, name="worker-a") as first:
        workers["worker-a"] = first
        workers["worker-b"] = client_for(server, name="worker-b")
        sessions = {name: session(trace_id, f"upload:{name}") for name in workers}
        reports = {name: {"job_id": job_id, "room": f"room-of-{name}"} for name in workers}
        audio = {name: f"audio of {name}".encode() for name in workers}
        assert sessions["worker-a"] != sessions["worker-b"]

        for name, client in workers.items():
            _write_trace_with_livekit_identity(client, trace_id, job_id=job_id)
            assert _upload_report(client, reports[name], audio[name], "call.wav").status_code == 202
            assert client.put(
                f"/ingest/v1/calls/{trace_id}/environment", json={"worker": name},
            ).status_code == 204
        for name, client in workers.items():
            deployment = f"upload:{name}"
            assert _wait_for_report(client, trace_id, reports[name], deployment) == reports[name]
            deadline = time.monotonic() + 8
            while client.get(audio_url(sessions[name])).status_code == 404 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert client.get(audio_url(sessions[name])).content == audio[name]
            assert client.get(f"{sessions[name]}/environment").json() == {"worker": name}
        assert len(first.get("/api/sessions").json()["sessions"]) == 2

        # Replacing one deployment's recording leaves the other's alone.
        assert _put_recording(workers["worker-a"], trace_id, "new.ogg", b"replacement").status_code == 204
        assert first.get(audio_url(sessions['worker-a'])).content == b"replacement"
        assert first.get(audio_url(sessions['worker-b'])).content == audio["worker-b"]

        # Deleting one call retires only its own job.
        assert first.delete(sessions["worker-a"]).status_code == 204
        assert first.get(f"{sessions['worker-a']}/trace").status_code == 404
        assert first.get(audio_url(sessions['worker-b'])).content == audio["worker-b"]
        assert _upload_report(workers["worker-a"], reports["worker-a"], audio["worker-a"]).status_code == 400
        assert _upload_report(workers["worker-b"], reports["worker-b"], audio["worker-b"]).status_code == 202
        assert _put_recording(workers["worker-a"], trace_id, "again.ogg", b"late").status_code == 404
        assert first.get(audio_url(sessions['worker-b'])).content == audio["worker-b"]
        assert _report_of(first, trace_id, "upload:worker-b") == reports["worker-b"]
