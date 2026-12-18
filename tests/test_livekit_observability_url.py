"""The no-code hookup against the installed LiveKit SDK.

LiveKit does not document LIVEKIT_OBSERVABILITY_URL, so this test runs the SDK's
own uploaders (its OTLP exporters and session-recording upload) against a real
Finchvox server. If an SDK upgrade changes the paths or the format, this fails
instead of Finchvox silently receiving nothing.

Nothing is patched. The SDK cannot send a Finchvox header: it signs a LiveKit JWT
and sends that as ``Authorization``. So the deployment's upload credential goes
in the URL (``<origin>/ingest/livekit/<token>``), Finchvox takes it from the
path, and the SDK's own header is ignored.
"""

import os
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

pytest.importorskip("livekit.agents")

from finchvox.call_catalog import deployment_storage_id
from finchvox.server import UnifiedServer
from tests.auth_helpers import audio_url, http_client, livekit_url

UPLOADER = Path(__file__).with_name("livekit_cloud_uploader.py")
JOB_ID = "AJ_compat"
AUDIO = b"OggS" + bytes(range(256)) * 16
SDK_ROUTES = {
    "/ingest/livekit/observability/traces/otlp/v0",
    "/ingest/livekit/observability/logs/otlp/v0",
    "/ingest/livekit/observability/metrics/otlp/v0",
    "/ingest/livekit/observability/recordings/v0",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RequestLog:
    """Records each request's final (credential-free) path and status."""

    def __init__(self, app):
        self.app = app
        self.seen = []

    async def __call__(self, scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.start":
                self.seen.append((scope["method"], scope["path"], message["status"]))
            await send(message)

        await self.app(scope, receive, record)


@pytest.fixture
def finchvox(tmp_path):
    port = _free_port()
    server = UnifiedServer(data_dir=tmp_path / "data", port=port)
    log = RequestLog(server.app)
    listener = uvicorn.Server(
        uvicorn.Config(log, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=listener.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not listener.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert listener.started
    yield server, f"http://127.0.0.1:{port}", tmp_path / "data", log
    listener.should_exit = True
    thread.join(timeout=10)


def upload_with_livekit_sdk(url, audio_path, *, expect_success=True, prompt_version=None):
    result = subprocess.run(
        [sys.executable, str(UPLOADER), JOB_ID, str(audio_path), *([prompt_version] if prompt_version else [])],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={
            **os.environ,
            "LIVEKIT_OBSERVABILITY_URL": url,
            # The release, as a Dockerfile ENV or a deployment manifest sets it for the worker.
            "OTEL_RESOURCE_ATTRIBUTES": "service.version=r42",
            # Ensure this call's first span batch waits for the final flush.
            "OTEL_BSP_SCHEDULE_DELAY": "60000",
            # The SDK signs its own JWT with these and sends it as Authorization.
            "LIVEKIT_API_KEY": "compat-key",
            "LIVEKIT_API_SECRET": "compat-secret-compat-secret-compat-secret",
        },
    )
    if expect_success:
        assert result.returncode == 0, result.stderr
        assert "uploaded" in result.stdout
    return result


def test_the_sdks_own_uploads_become_a_complete_session(finchvox, tmp_path):
    server, url, data_dir, log = finchvox
    audio_path = tmp_path / "audio.ogg"
    audio_path.write_bytes(AUDIO)
    upload_with_livekit_sdk(livekit_url(server, "compat", origin=url), audio_path)

    # All four of the SDK's own routes were accepted through the path credential,
    # and the credential never appears in the path the server handled.
    accepted = {path for method, path, status in log.seen if method == "POST" and status in (200, 202)}
    assert SDK_ROUTES <= accepted
    token = server.accounts.deployment("compat")
    assert not [path for _, path, _ in log.seen if token in path]

    with http_client(server, base_url=url) as client:
        [session] = client.get("/api/sessions").json()["sessions"]
        session_url = f"/api/sessions/{session['session_id']}"
        deadline = time.monotonic() + 5
        while True:
            raw = client.get(f"{session_url}/raw").json()
            if "livekit_session_report" in raw or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        span_names = {span["name"] for span in raw["traces"]}
        assert {"agent_session", "agent_turn"} <= span_names

        assert "hello from the agent" in str(raw["logs"])
        report = raw["livekit_session_report"]
        assert report["job_id"] == JOB_ID
        contents = [item.get("content") for item in report["chat_history"]["items"]]
        assert ["hello"] in contents and ["hi there"] in contents
        conversation = client.get(f"{session_url}/conversation").json()
        assert "مرحبا" in str(conversation)

        assert client.get(audio_url(session_url)).content == AUDIO
        trace = client.get(f"{session_url}/trace").json()
        assert trace["audio_start_time_unix_nano"] == int(
            report["audio_recording_started_at"] * 1_000_000_000
        )
        deadline = time.monotonic() + 5
        while True:
            logs = client.get(f"{session_url}/logs").json()
            if "outside an active span" in str(logs) or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert "outside an active span" in str(logs)
        assert "chat item" not in str(logs)
        # Neither the SDK's own JWT secret nor the path credential is stored.
        assert "compat-secret" not in str(raw)
        assert server.accounts.deployment("compat") not in str(raw)
        assert not (data_dir / "sessions").exists()

        # The tool's measurement, added with the OpenTelemetry API alone, survived the SDK's exporter.
        now = datetime.now(UTC)
        window = {"from": f"{now - timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}",
                  "to": f"{now + timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}"}
        response = client.post("/api/v1/query", headers=client.timing, json={
            "dataset": "measurements", **window, "group_by": ["labels.branch"],
            "metrics": [{"function": "count_distinct", "field": "business_id", "name": "bookings"}],
        })
        assert response.status_code == 200, response.text
        [group] = response.json()["groups"]
        assert (group["values"], group["metrics"]) == ({"labels.branch": "nasr-city"}, {"bookings": 1})

        # The release set for the worker survives LiveKit's own resource, so releases can be compared.
        response = client.post("/api/v1/query", headers=client.timing, json={"dataset": "calls", **window})
        [call] = response.json()["rows"]
        assert (call["service_name"], call["service_version"]) == ("livekit-agents", "r42")


def test_a_label_set_in_code_reaches_analysis(finchvox, tmp_path):
    """LiveKit's own set_tracer_provider with a finchvox.label in its metadata, beside the build's release stamp."""
    server, url, _, _ = finchvox
    audio_path = tmp_path / "audio.ogg"
    audio_path.write_bytes(AUDIO)
    upload_with_livekit_sdk(livekit_url(server, "compat", origin=url), audio_path, prompt_version="3")

    with http_client(server, base_url=url) as client:
        now = datetime.now(UTC)
        window = {"from": f"{now - timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}",
                  "to": f"{now + timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}"}
        deadline = time.monotonic() + 5
        while True:
            [session] = client.get("/api/sessions").json()["sessions"]
            raw = client.get(f"/api/sessions/{session['session_id']}/raw").json()
            if "livekit_session_report" in raw or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        # LiveKit still stamps the job ID on the spans, so the report and recording find the call.
        assert raw["livekit_session_report"]["job_id"] == JOB_ID
        response = client.post("/api/v1/query", headers=client.timing, json={"dataset": "calls", **window})
        [call] = response.json()["rows"]
        # The release from the build stamp (r42 in the worker's environment) and the label from the code.
        assert (call["service_name"], call["service_version"]) == ("kebab-voice", "r42")
        assert call["labels"] == {"prompt_version": "3"}
        response = client.post("/api/v1/query", headers=client.timing, json={"dataset": "turns", **window})
        assert {turn["labels"].get("prompt_version") for turn in response.json()["rows"]} == {"3"}


def test_the_sdk_cannot_upload_with_a_wrong_path_credential(finchvox, tmp_path):
    """The SDK's own LiveKit JWT is not a Finchvox credential: without the right
    path token nothing is stored, however valid the SDK's Authorization header."""
    server, url, _, log = finchvox
    audio_path = tmp_path / "audio.ogg"
    audio_path.write_bytes(AUDIO)

    upload_with_livekit_sdk(f"{url}/ingest/livekit/not-a-credential", audio_path, expect_success=False)

    assert not [item for item in log.seen if item[0] == "POST" and item[2] < 300]
    assert {status for method, _, status in log.seen if method == "POST"} == {401}
    with http_client(server, base_url=url) as client:
        assert client.get("/api/sessions").json()["total_count"] == 0


def test_large_recording_round_trips_over_http(finchvox):
    server, url, _, _ = finchvox
    trace_id = "a" * 32
    # The deployment comes from the credential, so the stored call is namespaced.
    session_id = deployment_storage_id("upload:test-worker", trace_id)
    recording = b"OggS" * (8 * 1024 * 1024)
    with http_client(server, base_url=url) as client:
        response = client.put(
            f"/ingest/v1/calls/{trace_id}/recording",
            files={"audio": ("test.ogg", recording, "audio/ogg")},
        )
        assert response.status_code == 204
        assert client.get(f"/api/v1/sessions/{session_id}/audio").status_code == 404

        traces = ExportTraceServiceRequest()
        traces.resource_spans.add().scope_spans.add().spans.add(
            trace_id=bytes.fromhex(trace_id), span_id=b"\x01" * 8, name="agent_session",
        )
        response = client.post(
            "/ingest/otlp/v1/traces", content=traces.SerializeToString(),
            headers={"Content-Type": "application/x-protobuf"},
        )
        assert response.content == b""
        assert client.get(f"/api/v1/sessions/{session_id}/audio").content == recording
