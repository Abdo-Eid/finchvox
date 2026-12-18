"""Docker setup for the Finchvox server.

The configuration checks always run. The smoke test builds and runs the real
container, which takes minutes, so it only runs when FINCHVOX_DOCKER_TESTS=1 and
Docker is available:

    FINCHVOX_DOCKER_TESTS=1 uv run --extra livekit --extra dev pytest tests/test_docker.py
"""

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
import uuid
import zipfile
from pathlib import Path
from urllib.error import HTTPError

import pytest
import yaml

from tests.auth_helpers import issued

ROOT = Path(__file__).resolve().parent.parent


def _compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


class TestConfiguration:
    def test_published_port_stays_on_this_machine(self):
        """Plain HTTP carries passwords and call data, so it must not reach the network."""
        ports = _compose()["services"]["finchvox"]["ports"]

        assert ports == ["127.0.0.1:${FINCHVOX_HTTP_PORT:-3000}:3000"]
        assert "EXPOSE 3000\n" in (ROOT / "Dockerfile").read_text()

    def test_server_accepts_traffic_from_outside_the_container(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        final_stage = dockerfile.rsplit("\nFROM ", 1)[1]

        assert "FINCHVOX_SERVER__HOST=0.0.0.0" in final_stage
        assert "FINCHVOX_SERVER__DATA_DIR=/data" in final_stage

    def test_sessions_live_in_a_named_volume(self):
        compose = _compose()

        assert "finchvox-data:/data" in compose["services"]["finchvox"]["volumes"]
        assert "finchvox-data" in compose["volumes"]

    def test_image_runs_as_a_non_root_user_without_uv(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        final_stage = dockerfile.rsplit("\nFROM ", 1)[1]

        command = next(
            line for line in final_stage.splitlines() if line.startswith("CMD ")
        )

        assert "USER finchvox" in final_stage
        assert "chown finchvox:finchvox /data" in final_stage
        # Started directly, so `docker stop` reaches the server's shutdown handler.
        assert command.startswith('CMD ["finchvox", "start"')

    def test_image_uses_plain_uvicorn_from_project_dependencies(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        dockerfile = (ROOT / "Dockerfile").read_text()
        uvicorn = [
            dep for dep in project["project"]["dependencies"] if dep.startswith("uvicorn")
        ]

        assert len(uvicorn) == 1
        assert uvicorn[0].startswith("uvicorn>=")
        assert "--no-install-package" not in dockerfile

    def test_finchvox_is_rebuilt_from_the_copied_source(self):
        # uv's build cache is keyed on pyproject.toml, so without this a rebuild
        # reuses the previous Finchvox wheel and serves stale code and UI files.
        dockerfile = (ROOT / "Dockerfile").read_text()
        project_install = [line for line in dockerfile.splitlines() if "uv sync" in line][-1]

        assert "--reinstall-package finchvox" in project_install

    def test_build_context_leaves_out_unrelated_folders(self):
        ignored = (ROOT / ".dockerignore").read_text().split()

        for entry in ("private/", "docs/", "docs-site/", "**/.env", "**/.venv/"):
            assert entry in ignored


def _docker_ready() -> bool:
    if os.environ.get("FINCHVOX_DOCKER_TESTS") != "1" or not shutil.which("docker"):
        return False
    result = subprocess.run(["docker", "info"], capture_output=True, check=False)
    return result.returncode == 0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(
    not _docker_ready(), reason="set FINCHVOX_DOCKER_TESTS=1 with Docker running"
)
class TestContainerSmoke:
    TRACE_ID = "abcdef0123456789abcdef0123456789"

    @pytest.fixture
    def stack(self):
        project = f"finchvox-test-{uuid.uuid4().hex[:8]}"
        http_port = _free_port()
        env = {
            **os.environ,
            "FINCHVOX_HTTP_PORT": str(http_port),
            "FINCHVOX_SERVER__MAX_IMPORT_MB": "128",
        }
        base = ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yaml")]

        def compose(*args, check=True, timeout=600):
            return subprocess.run(
                [*base, *args], cwd=ROOT, env=env, capture_output=True, text=True,
                check=check, timeout=timeout,
            )

        if os.environ.get("FINCHVOX_DOCKER_PREBUILT") == "1":
            compose("up", "-d", "--no-build", "--pull", "never")
        else:
            compose("up", "-d", "--build")
        try:
            yield compose, f"http://127.0.0.1:{http_port}"
        finally:
            compose("down", "-v", check=False)

    @staticmethod
    def _wait_until_healthy(compose, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            container = compose("ps", "-q", "finchvox").stdout.strip()
            state = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Health.Status}}", container],
                capture_output=True, text=True, check=False,
            ).stdout.strip()
            if state == "healthy":
                return
            time.sleep(1)
        pytest.fail(f"container did not become healthy; logs:\n{compose('logs').stdout}")

    @staticmethod
    def _sign_in(compose, base_url):
        """Claim the first admin with the code the container printed, then sign in."""
        import httpx2

        logs = compose("logs", "finchvox").stdout
        code = logs.split("First-admin setup code (valid for one hour): ", 1)[1].split()[0]
        client = httpx2.Client(base_url=base_url, headers={"Origin": base_url}, timeout=30)
        details = {"username": "operator", "password": "docker smoke test password"}
        # Setup signs the new admin in.
        assert client.post("/auth/setup", data={**details, "code": code}).status_code == 303
        assert client.get("/api/sessions").status_code == 200
        return client

    def _send_span(self, base_url, token):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor

        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(
            endpoint=f"{base_url}/ingest/otlp/v1/traces", headers={"Authorization": f"Bearer {token}"},
        )))
        with provider.get_tracer("docker-smoke").start_as_current_span("agent_session") as span:
            trace_id = format(span.get_span_context().trace_id, "032x")
        provider.shutdown()
        return trace_id

    @staticmethod
    def _sessions(client):
        return {s["session_id"] for s in client.get("/api/sessions").json()["sessions"]}

    def test_container_end_to_end(self, stack, tmp_path):
        from finchvox.call_catalog import deployment_storage_id

        compose, base_url = stack
        self._wait_until_healthy(compose)
        with urllib.request.urlopen(f"{base_url}/health", timeout=10) as response:
            assert json.load(response)["status"] == "healthy"
        with pytest.raises(HTTPError) as anonymous:
            urllib.request.urlopen(f"{base_url}/api/sessions", timeout=10)
        assert anonymous.value.code == 401
        client = self._sign_in(compose, base_url)

        settings = client.get("/api/settings/server").json()
        assert settings["max_import_mb"] == 128
        assert settings["data_dir"] == "/data"

        # The UI and its assets are served from the installed package.
        for path in ("/", "/js/session_detail.js"):
            assert client.get(path).status_code == 200
        # ...and they are this checkout's files, not a cached earlier build.
        assert client.get("/css/app.css").content == (ROOT / "ui" / "css" / "app.css").read_bytes()

        team = client.post("/settings/team", data={"action": "issue-uploader", "username": "docker"}).text
        token = issued(team, "FINCHVOX_UPLOAD_TOKEN=")
        upload = {"Authorization": f"Bearer {token}"}
        timing_page = client.post("/settings/assistants", data={
            "action": "create", "name": "Docker smoke test", "access": "numbers", "client": "script",
            "form_id": uuid.uuid4().hex,
        }).text
        timing = {"Authorization": "Bearer " + issued(timing_page)}

        # A span sent from this machine becomes a session.
        trace_id = self._send_span(base_url, token)
        session_id = deployment_storage_id("upload:docker", trace_id)
        deadline = time.monotonic() + 15
        while session_id not in self._sessions(client) and time.monotonic() < deadline:
            time.sleep(0.5)
        assert session_id in self._sessions(client)

        # The base image can index saved LiveKit spans without the optional SDK.
        deadline = time.monotonic() + 15
        while True:
            response = client.get(f"/api/v1/sessions/{session_id}/spans", headers=timing)
            if response.status_code == 200:
                assert [span["name"] for span in response.json()["spans"]] == ["agent_session"]
                break
            assert response.status_code in (404, 503) and time.monotonic() < deadline, response.text
            time.sleep(0.25)

        # A recording uploads, and the session downloads with it.
        recording = os.urandom(50_000)
        uploaded = client.put(f"/ingest/v1/calls/{trace_id}/recording", headers=upload,
                              files={"audio": ("call.ogg", recording, "audio/ogg")})
        assert uploaded.status_code == 204, uploaded.text
        downloaded = client.get(f"/api/sessions/{session_id}/download").content
        with zipfile.ZipFile(io.BytesIO(downloaded)) as zf:
            assert zf.read(f"{session_id}/audio.ogg") == recording

        # Use the installed SDK's actual redirected upload path against the image.
        # The uploader has only a job ID for the recording, so this also checks
        # collector matching after the SDK flushes its traces.
        before = self._sessions(client)
        audio_path = tmp_path / "sdk.ogg"
        audio_path.write_bytes(b"OggS" + recording)
        result = subprocess.run(
            [sys.executable, str(ROOT / "tests" / "livekit_cloud_uploader.py"),
             "AJ_docker_smoke", str(audio_path)],
            env={
                **os.environ,
                # The unmodified SDK, with the credential in the path it builds on.
                "LIVEKIT_OBSERVABILITY_URL": f"{base_url}/ingest/livekit/{token}",
                "OTEL_BSP_SCHEDULE_DELAY": "60000",
                "LIVEKIT_API_KEY": "compat-key",
                "LIVEKIT_API_SECRET": "compat-secret-compat-secret-compat-secret",
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        new_sessions = self._sessions(client) - before
        assert len(new_sessions) == 1
        sdk_trace = new_sessions.pop()
        deadline = time.monotonic() + 10
        while True:
            conversation = client.get(f"/api/sessions/{sdk_trace}/conversation").json()
            if conversation["source"] == "livekit_session_report":
                break
            assert time.monotonic() < deadline, "SDK recording did not attach"
            time.sleep(0.2)
        assert client.get(f"/api/v1/sessions/{sdk_trace}/audio").content == audio_path.read_bytes()

        # The server runs as a non-root user.
        user_id = compose("exec", "-T", "finchvox", "id", "-u").stdout.strip()
        assert user_id != "0"

        # Uvicorn's optional packages are really absent from the image.
        missing = compose(
            "exec", "-T", "finchvox", "python", "-c",
            "import importlib.util as u; print(all(u.find_spec(p) is None "
            "for p in ('uvloop', 'httptools', 'websockets', 'watchfiles')))",
        ).stdout.strip()
        assert missing == "True"

        # It shuts down cleanly well within Docker's 10 s grace period.
        started = time.monotonic()
        compose("stop", "finchvox")
        assert time.monotonic() - started < 9
        container = compose("ps", "-a", "-q", "finchvox").stdout.strip()
        exit_code = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.ExitCode}}", container],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert exit_code == "0"

        # Sessions survive a restart.
        compose("start", "finchvox")
        self._wait_until_healthy(compose)
        assert session_id in self._sessions(client)
