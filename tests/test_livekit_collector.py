import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

from finchvox.collector import collector_routes
from finchvox.server import UnifiedServer


@pytest.fixture
def livekit_collector(tmp_path: Path):
    with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
        yield client


def test_livekit_report_is_saved_with_session(livekit_collector):
    client = livekit_collector
    trace_id = "0123456789abcdef0123456789abcdef"
    report = {"room_name": "local-room", "events": [{"type": "handoff"}]}

    response = client.post(f"/collector/livekit/{trace_id}/report", json=report)

    assert response.status_code == 201
    _write_trace_with_livekit_identity(client, trace_id)
    assert client.get(f"/api/sessions/{trace_id}/raw").json()["livekit_session_report"] == report


def test_livekit_audio_accepts_supported_finalized_recording(livekit_collector):
    client = livekit_collector
    trace_id = "abcdef0123456789abcdef0123456789"
    audio = b"webm" + (b"\x00" * 128)
    _write_trace_with_livekit_identity(client, trace_id)

    response = client.post(
        f"/collector/livekit/{trace_id}/audio",
        files={"audio": ("session.webm", audio, "audio/webm")},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["format"] == "webm"
    assert payload["size_bytes"] == len(audio)
    assert client.get(f"/api/sessions/{trace_id}/audio").content == audio


def test_livekit_collector_rejects_bad_trace_id(livekit_collector):
    client = livekit_collector

    report_response = client.post("/collector/livekit/not-a-trace/report", json={})
    audio_response = client.post(
        "/collector/livekit/not-a-trace/audio",
        files={"audio": ("session.wav", b"audio", "audio/wav")},
    )

    assert report_response.status_code == 400
    assert audio_response.status_code == 400


def test_livekit_collector_rejects_unsupported_audio(livekit_collector):
    client = livekit_collector
    trace_id = "0123456789abcdef0123456789abcdef"

    response = client.post(
        f"/collector/livekit/{trace_id}/audio",
        files={"audio": ("session.exe", b"nope", "application/octet-stream")},
    )

    assert response.status_code == 415


def test_livekit_audio_enforces_final_recording_limit_and_cleans_partial_file(
    livekit_collector, monkeypatch
):
    from finchvox.collector import collector_routes

    client = livekit_collector
    trace_id = "fedcba9876543210fedcba9876543210"
    monkeypatch.setattr(collector_routes, "MAX_FINAL_AUDIO_FILE_SIZE", 4)

    response = client.post(
        f"/collector/livekit/{trace_id}/audio",
        files={"audio": ("session.webm", b"12345", "audio/webm")},
    )

    assert response.status_code == 413
    assert client.get(f"/api/sessions/{trace_id}/audio").status_code == 404


class TestAudioBodyLimits:
    """Oversized audio must be refused while arriving, before it reaches temp storage."""

    TRACE_ID = "fedcba9876543210fedcba9876543210"
    METADATA = json.dumps(
        {
            "chunk_number": 0,
            "timestamp": "2026-01-01T00:00:00",
            "sample_rate": 16000,
            "num_channels": 1,
        }
    )

    @pytest.fixture
    def limited_collector(self, tmp_path: Path, monkeypatch):
        # Limits are read when the routes are registered, so patch them first.
        monkeypatch.setattr(collector_routes, "MAX_AUDIO_FILE_SIZE", 10)
        monkeypatch.setattr(collector_routes, "MAX_FINAL_AUDIO_FILE_SIZE", 10)
        monkeypatch.setattr(collector_routes, "UPLOAD_BODY_MARGIN_BYTES", 1024)
        with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
            yield client

    def _final_url(self):
        return f"/collector/livekit/{self.TRACE_ID}/audio"

    def _chunk_url(self):
        return f"/collector/audio/{self.TRACE_ID}/chunk"

    def test_oversized_final_recording_is_refused_on_arrival(self, limited_collector):
        client = limited_collector

        response = client.post(
            self._final_url(),
            files={"audio": ("session.webm", b"x" * 5000, "audio/webm")},
        )

        assert response.status_code == 413
        # This wording comes from the body limit, not the route's later file check.
        assert response.text == "Content Too Large"
        assert client.get(f"/api/sessions/{self.TRACE_ID}/audio").status_code == 404

    def test_oversized_chunk_is_refused_on_arrival(self, limited_collector):
        client = limited_collector

        response = client.post(
            self._chunk_url(),
            files={"audio": ("chunk.wav", b"x" * 5000, "audio/wav")},
            data={"metadata": self.METADATA},
        )

        assert response.status_code == 413
        assert response.text == "Content Too Large"
        assert client.get(f"/collector/audio/{self.TRACE_ID}/chunks").json()["chunk_count"] == 0

    @pytest.mark.parametrize("url_name", ["_final_url", "_chunk_url"])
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

        response = client.post(
            getattr(self, url_name)(),
            content=body_chunks(),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )

        assert response.status_code == 413

    def test_file_just_over_its_limit_still_gets_the_precise_error(
        self, limited_collector
    ):
        client = limited_collector

        response = client.post(
            self._final_url(),
            files={"audio": ("session.webm", b"x" * 11, "audio/webm")},
        )

        assert response.status_code == 413
        assert "exceeds" in response.json()["detail"]

    def test_file_exactly_at_its_limit_is_accepted(self, limited_collector):
        client = limited_collector

        final = client.post(
            self._final_url(),
            files={"audio": ("session.webm", b"x" * 10, "audio/webm")},
        )
        chunk = client.post(
            self._chunk_url(),
            files={"audio": ("chunk.wav", b"x" * 10, "audio/wav")},
            data={"metadata": self.METADATA},
        )

        assert final.status_code == 201
        assert chunk.status_code == 201

    def test_body_limit_does_not_affect_other_collector_routes(
        self, limited_collector
    ):
        client = limited_collector

        response = client.post(
            f"/collector/livekit/{self.TRACE_ID}/report",
            json={"note": "x" * 5000},
        )

        assert response.status_code == 201


class TestRecordingReplacement:
    """A recording is replaced only once its new copy is complete."""

    TRACE_ID = "0123456789abcdef0123456789abcdef"

    @pytest.fixture
    def collector(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(collector_routes, "MAX_FINAL_AUDIO_FILE_SIZE", 10)
        with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
            _write_trace_with_livekit_identity(client, self.TRACE_ID)
            yield client

    def _audio_url(self):
        return f"/api/sessions/{self.TRACE_ID}/audio"

    def _upload(self, client, filename: str, data: bytes):
        return client.post(
            f"/collector/livekit/{self.TRACE_ID}/audio",
            files={"audio": (filename, data, "application/octet-stream")},
        )

    def test_upload_replaces_the_previous_recording(self, collector):
        client = collector

        assert self._upload(client, "a.ogg", b"first").status_code == 201
        assert self._upload(client, "b.ogg", b"second").status_code == 201

        assert client.get(self._audio_url()).content == b"second"

    def test_failed_upload_keeps_the_previous_recording(self, collector):
        client = collector
        self._upload(client, "a.ogg", b"original")

        response = self._upload(client, "b.ogg", b"x" * 11)

        assert response.status_code == 413
        assert client.get(self._audio_url()).content == b"original"

    def test_playback_start_changes_only_when_replacement_audio_is_published(self, collector):
        client = collector
        report = f"/collector/livekit/{self.TRACE_ID}/report"
        trace = f"/api/sessions/{self.TRACE_ID}/trace"

        assert client.post(report, json={"audio_recording_started_at": 1_790_000_000}).status_code == 201
        assert self._upload(client, "old.ogg", b"original").status_code == 201
        assert client.post(report, json={"audio_recording_started_at": 1_790_000_005}).status_code == 201
        assert self._upload(client, "new.ogg", b"x" * 11).status_code == 413
        assert client.get(trace).json()["audio_start_time_unix_nano"] == 1_790_000_000_000_000_000
        assert client.get(self._audio_url()).content == b"original"

        archive = client.get(f"/api/sessions/{self.TRACE_ID}/download")
        assert archive.status_code == 200
        restored = client.post(
            "/api/sessions/upload", files={"file": ("session.zip", archive.content, "application/zip")}
        )
        assert restored.status_code == 200
        assert client.get(trace).json()["audio_start_time_unix_nano"] == 1_790_000_000_000_000_000

        assert self._upload(client, "new.ogg", b"new").status_code == 201
        assert client.get(trace).json()["audio_start_time_unix_nano"] == 1_790_000_005_000_000_000
        assert client.get(self._audio_url()).content == b"new"

    def test_new_format_replaces_a_recording_in_another_format(self, collector):
        client = collector
        self._upload(client, "a.webm", b"webm")

        response = self._upload(client, "b.ogg", b"ogg")

        assert response.status_code == 201
        playback = client.get(self._audio_url())
        assert playback.content == b"ogg"
        assert playback.headers["content-type"] == "audio/ogg"

    def test_concurrent_uploads_leave_one_complete_recording(self, collector):
        first, second = b"A" * 10, b"B" * 10
        with ThreadPoolExecutor(max_workers=2) as pool:
            uploads = [pool.submit(self._upload, collector, "a.ogg", data) for data in (first, second)]
            assert all(upload.result(timeout=8).status_code == 201 for upload in uploads)
        assert collector.get(self._audio_url()).content in (first, second)


_JSON_TRACE_ID = "fedcba9876543210fedcba9876543210"
JSON_ROUTES = [
    pytest.param(f"/collector/livekit/{_JSON_TRACE_ID}/report", id="report"),
    pytest.param("/collector/livekit/report", id="report-auto"),
    pytest.param(f"/collector/environment/{_JSON_TRACE_ID}", id="environment"),
]


class TestJsonBodyLimits:
    """JSON routes read the whole body into memory, so its size must be limited."""

    TRACE_ID = _JSON_TRACE_ID

    @pytest.fixture
    def limited_client(self, tmp_path: Path, monkeypatch):
        # Limits are read when the routes are registered, so patch them first.
        monkeypatch.setattr(collector_routes, "MAX_JSON_BODY_BYTES", 1024)
        with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
            yield client

    @pytest.mark.parametrize("url", JSON_ROUTES)
    def test_oversized_body_is_refused(self, limited_client, url):
        response = limited_client.post(url, json={"note": "x" * 5000})

        assert response.status_code == 413

    @pytest.mark.parametrize("url", JSON_ROUTES)
    def test_oversized_body_without_content_length_is_refused(
        self, limited_client, url
    ):
        def body_chunks():
            yield json.dumps({"note": "x" * 5000}).encode()

        response = limited_client.post(
            url,
            content=body_chunks(),
            headers={"Content-Type": "application/json"},
        )

        assert response.status_code == 413

    @pytest.mark.parametrize("url", JSON_ROUTES)
    def test_invalid_json_within_the_limit_is_still_a_400(self, limited_client, url):
        for body in (b"not json", b"\x81\xff"):
            response = limited_client.post(url, content=body)

            assert response.status_code == 400
            assert response.json()["detail"] == "Invalid JSON"

    def test_deeply_nested_json_is_a_400(self, tmp_path):
        with TestClient(UnifiedServer(data_dir=tmp_path).app) as client:
            response = client.post(
                f"/collector/environment/{self.TRACE_ID}",
                content=b"[" * 200_000,
            )

        assert response.status_code == 400

    def test_body_within_the_limit_is_stored(self, limited_client):
        response = limited_client.post(
            f"/collector/livekit/{self.TRACE_ID}/report", json={"note": "small"}
        )

        assert response.status_code == 201
        _write_trace_with_livekit_identity(limited_client, self.TRACE_ID)
        assert limited_client.get(f"/api/sessions/{self.TRACE_ID}/raw").json()["livekit_session_report"] == {"note": "small"}


def _write_trace_with_livekit_identity(client, trace_id: str, **identity):
    request = ExportTraceServiceRequest()
    request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=bytes.fromhex(trace_id), span_id=b"\x01" * 8, name="agent_session",
        start_time_unix_nano=1, end_time_unix_nano=2,
        attributes=[KeyValue(key=key, value=AnyValue(string_value=value)) for key, value in identity.items()],
    )
    response = client.post("/observability/traces/otlp/v0", content=request.SerializeToString())
    assert response.status_code == 200 and response.content == b""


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

    response = client.post("/collector/livekit/report", json=report)

    assert response.status_code == 201
    assert response.json()["trace_id"] == trace_id
    assert client.get(f"/api/sessions/{trace_id}/raw").json()["livekit_session_report"] == report


def test_livekit_report_can_resolve_trace_from_current_bare_context_ids(livekit_collector):
    client = livekit_collector
    trace_id = "33333333333333333333333333333333"
    _write_trace_with_livekit_identity(
        client,
        trace_id,
        job_id="AJ_current_123",
        room_id="RM_current_123",
    )

    response = client.post(
        "/collector/livekit/report",
        json={
            "job_id": "AJ_current_123",
            "room_id": "RM_current_123",
            "room": "current-room",
            "events": [],
        },
    )

    assert response.status_code == 201
    assert response.json()["trace_id"] == trace_id


def test_livekit_report_requires_a_job_or_explicit_trace_id(livekit_collector):
    client = livekit_collector
    trace_id = "22222222222222222222222222222222"
    _write_trace_with_livekit_identity(
        client,
        trace_id,
        **{"lk.pii.room_name": "room-by-name"},
    )

    response = client.post(
        "/collector/livekit/report",
        json={"room": "room-by-name", "events": []},
    )

    assert response.status_code == 404
    assert client.post(f"/collector/livekit/{trace_id}/report", json={"room": "room-by-name"}).status_code == 201


def test_livekit_report_auto_resolve_returns_actionable_404(livekit_collector):
    client = livekit_collector

    response = client.post(
        "/collector/livekit/report",
        json={"job_id": "AJ_missing", "room_id": "RM_missing"},
    )

    assert response.status_code == 404
    assert "Flush traces first" in response.json()["detail"]


def test_livekit_report_does_not_attach_to_an_older_job_in_the_same_room(livekit_collector):
    client = livekit_collector
    previous_trace = "4" * 32
    _write_trace_with_livekit_identity(client, previous_trace, job_id="AJ_old", room_id="RM_1")
    report = {"job_id": "AJ_new", "room_id": "RM_1"}

    assert client.post("/collector/livekit/report", json=report).status_code == 404
    assert "livekit_session_report" not in client.get(f"/api/sessions/{previous_trace}/raw").json()

    matching_trace = "5" * 32
    _write_trace_with_livekit_identity(client, matching_trace, job_id="AJ_new", room_id="RM_1")
    response = client.post("/collector/livekit/report", json=report)
    assert response.status_code == 201
    assert response.json()["trace_id"] == matching_trace
