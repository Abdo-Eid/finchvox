"""The no-code hookup against the installed LiveKit SDK.

LiveKit does not document LIVEKIT_OBSERVABILITY_URL, so this test runs the SDK's
own uploaders (its OTLP exporters and session-recording upload) against a real
Finchvox server. If an SDK upgrade changes the paths or the format, this fails
instead of Finchvox silently receiving nothing.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

import pytest
import uvicorn
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

pytest.importorskip("livekit.agents")

from finchvox.server import UnifiedServer

UPLOADER = Path(__file__).with_name("livekit_cloud_uploader.py")
JOB_ID = "AJ_compat"
AUDIO = b"OggS" + bytes(range(256)) * 16


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def finchvox_url(tmp_path):
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            UnifiedServer(data_dir=tmp_path / "data").app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}", tmp_path / "data"
    server.should_exit = True
    thread.join(timeout=10)


def upload_with_livekit_sdk(url, audio_path):
    result = subprocess.run(
        [sys.executable, str(UPLOADER), JOB_ID, str(audio_path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={
            **os.environ,
            "LIVEKIT_OBSERVABILITY_URL": url,
            # Ensure this call's first span batch waits for the final flush.
            "OTEL_BSP_SCHEDULE_DELAY": "60000",
            "LIVEKIT_API_KEY": "compat-key",
            "LIVEKIT_API_SECRET": "compat-secret-compat-secret-compat-secret",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "uploaded" in result.stdout


def test_the_sdks_own_uploads_become_a_complete_session(finchvox_url, tmp_path):
    url, data_dir = finchvox_url
    audio_path = tmp_path / "audio.ogg"
    audio_path.write_bytes(AUDIO)
    upload_with_livekit_sdk(url, audio_path)

    with urllib.request.urlopen(f"{url}/api/sessions", timeout=5) as response:
        [session] = json.load(response)["sessions"]
    trace_id = session["session_id"]
    session_url = f"{url}/api/sessions/{trace_id}"
    deadline = time.monotonic() + 5
    while True:
        with urllib.request.urlopen(f"{session_url}/raw", timeout=5) as response:
            raw = json.load(response)
        if "livekit_session_report" in raw or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    span_names = {span["name"] for span in raw["traces"]}
    assert {"agent_session", "agent_turn"} <= span_names

    assert "hello from the agent" in json.dumps(raw["logs"])
    report = raw["livekit_session_report"]
    assert report["job_id"] == JOB_ID
    contents = [item.get("content") for item in report["chat_history"]["items"]]
    assert ["hello"] in contents and ["hi there"] in contents
    with urllib.request.urlopen(f"{url}/api/sessions/{trace_id}/conversation", timeout=5) as response:
        conversation = json.load(response)
    assert "مرحبا" in json.dumps(conversation, ensure_ascii=False)

    with urllib.request.urlopen(f"{session_url}/audio", timeout=5) as response:
        assert response.read() == AUDIO
    with urllib.request.urlopen(f"{url}/api/sessions/{trace_id}/trace", timeout=5) as response:
        trace = json.load(response)
    assert trace["audio_start_time_unix_nano"] == int(
        report["audio_recording_started_at"] * 1_000_000_000
    )
    logs_url = f"{url}/api/sessions/{trace_id}/logs"
    deadline = time.monotonic() + 5
    while True:
        with urllib.request.urlopen(logs_url, timeout=5) as response:
            logs = json.load(response)
        if "outside an active span" in json.dumps(logs) or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert "outside an active span" in json.dumps(logs)
    assert "chat item" not in json.dumps(logs)
    assert "compat-secret" not in json.dumps(raw)
    assert not (data_dir / "sessions").exists()


def test_large_recording_round_trips_over_http(finchvox_url):
    url, _ = finchvox_url
    trace_id = "a" * 32
    recording = b"OggS" * (8 * 1024 * 1024)
    boundary = "finchvox-test-recording"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="audio"; filename="test.ogg"\r\n'
        "Content-Type: audio/ogg\r\n\r\n"
    ).encode() + recording + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        f"{url}/collector/livekit/{trace_id}/audio",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        assert response.status == 201
    with pytest.raises(HTTPError) as hidden:
        urllib.request.urlopen(f"{url}/api/sessions/{trace_id}/audio", timeout=15)
    assert hidden.value.code == 404

    traces = ExportTraceServiceRequest()
    traces.resource_spans.add().scope_spans.add().spans.add(
        trace_id=bytes.fromhex(trace_id), span_id=b"\x01" * 8, name="agent_session",
    )
    request = urllib.request.Request(
        f"{url}/observability/traces/otlp/v0", data=traces.SerializeToString(),
        headers={"Content-Type": "application/x-protobuf"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        assert response.read() == b""
    with urllib.request.urlopen(
        f"{url}/api/sessions/{trace_id}/audio", timeout=15
    ) as response:
        assert response.read() == recording
