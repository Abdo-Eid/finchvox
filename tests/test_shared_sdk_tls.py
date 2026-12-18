"""Opt-in: real SDK uploaders, Caddy, and trusted loopback HTTPS."""

import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from finchvox.call_catalog import deployment_storage_id
from finchvox.config import AccessSettings, FinchvoxConfig
from finchvox.server import UnifiedServer
from tests.auth_helpers import audio_url

pytestmark = pytest.mark.skipif(
    os.getenv("FINCHVOX_SHARED_SDK_TEST") != "1", reason="Uses Docker and ffmpeg",
)
CADDY = "caddy@sha256:ba5419d52b77fc3e52d78418342ed27f009d9d36dbae790d12a5dfbbde1b4ab7"
UPLOADER = Path(__file__).with_name("livekit_cloud_uploader.py")


def _certificates(directory):
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Finchvox synthetic test CA")])
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])

    def certificate(subject, key):
        now = datetime.now(UTC)
        return (x509.CertificateBuilder().issuer_name(ca_name).subject_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False))

    ca = certificate(ca_name, ca_key).add_extension(
        x509.BasicConstraints(ca=True, path_length=0), critical=True,
    ).add_extension(
        x509.KeyUsage(False, False, False, False, False, True, True, None, None), critical=True,
    ).sign(ca_key, hashes.SHA256())
    leaf = certificate(server_name, server_key).add_extension(
        x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False,
    ).add_extension(
        x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False,
    ).sign(ca_key, hashes.SHA256())
    ca_file, cert_file, key_file = (directory / name for name in ("ca.pem", "server.pem", "server-key.pem"))
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(server_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return ca_file, cert_file, key_file


def _port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _docker(*args, **kwargs):
    return subprocess.run(["docker", *args], text=True, capture_output=True, check=True, timeout=60, **kwargs).stdout


def test_worker_can_redirect_all_signals_through_an_upload_relay(tmp_path):
    ca, cert, key = _certificates(tmp_path)
    port, relay_port = _port(), _port()
    origin = f"https://127.0.0.1:{port}"
    settings = AccessSettings(origin=origin, tls_certificate=str(cert), tls_private_key=str(key))
    unified = UnifiedServer(data_dir=tmp_path / "data", config=FinchvoxConfig(access=settings), port=port)
    setup = unified.accounts.setup_code()
    token = unified.accounts.deployment("sdk-worker")
    relay_config = tmp_path / "Caddyfile"
    relay_config.write_text(f"""
{{
    admin off
}}
:3800 {{
    log
    @uploads {{
        method POST
        path /observability/traces/otlp/v0 /observability/logs/otlp/v0 /observability/metrics/otlp/v0 /observability/recordings/v0
    }}
    handle @uploads {{
        reverse_proxy https://host.docker.internal:{port} {{
            header_up Host 127.0.0.1:{port}
            header_up Authorization "Bearer {{env.FINCHVOX_UPLOAD_TOKEN}}"
            transport http {{
                tls_server_name 127.0.0.1
                tls_trust_pool file /test/ca.pem
            }}
        }}
    }}
    handle {{
        respond 404
    }}
}}
""", encoding="utf-8")
    wav = tmp_path / "test.ogg"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "libopus", str(wav)],
        check=True, timeout=15,
    )
    client_options = {"verify": ssl.create_default_context(cafile=str(ca)), "timeout": 5}
    server = uvicorn.Server(uvicorn.Config(
        unified.app, host="0.0.0.0", port=port, ssl_certfile=str(cert), ssl_keyfile=str(key),
        proxy_headers=False, access_log=False,
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    container = None
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.05)
        assert server.started
        with httpx2.Client(base_url=origin, **client_options) as browser:
            password = "synthetic shared SDK verification"
            assert browser.post("/auth/setup", data={
                "code": setup, "username": "operator", "password": password,
            }, headers={"Origin": origin}).status_code == 303
            assert browser.post("/auth/sign-in", data={
                "username": "operator", "password": password,
            }, headers={"Origin": origin}).status_code == 303
            container = _docker(
                "run", "--rm", "-d", "-p", f"127.0.0.1:{relay_port}:3800",
                *(["--add-host", "host.docker.internal:host-gateway"] if sys.platform.startswith("linux") else []),
                "-v", f"{relay_config}:/test/Caddyfile:ro", "-v", f"{ca}:/test/ca.pem:ro",
                "--env", "FINCHVOX_UPLOAD_TOKEN",
                CADDY, "caddy", "run", "--config", "/test/Caddyfile", "--adapter", "caddyfile",
                env={**os.environ, "FINCHVOX_UPLOAD_TOKEN": token},
            ).strip()
            relay = f"http://127.0.0.1:{relay_port}"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    if httpx2.get(relay, timeout=1).status_code == 404:
                        break
                except httpx2.RequestError:
                    time.sleep(.1)
            else:
                pytest.fail("Upload relay did not start")
            # The test credential supplied to the SDK is intentionally unrelated
            # to Finchvox. Only Caddy is configured with the Finchvox credential.
            root = os.environ.get("FINCHVOX_SHARED_SDK_PYTHON", sys.executable)
            result = subprocess.run(
                [root, str(UPLOADER), "AJ_shared_compat", str(wav)], capture_output=True, text=True, timeout=90, check=False,
                env={**os.environ, "LIVEKIT_OBSERVABILITY_URL": relay, "LIVEKIT_API_KEY": "synthetic-lived-sdk",
                     "LIVEKIT_API_SECRET": "synthetic-livekit-secret-does-not-authenticate-at-finchvox",
                     "OTEL_BSP_SCHEDULE_DELAY": "60000"},
            )
            assert result.returncode == 0, result.stderr
            logs = subprocess.run(
                ["docker", "logs", container], capture_output=True, text=True, timeout=10, check=True,
            ).stderr
            responses = {}
            for line in logs.splitlines():
                event = json.loads(line)
                if event.get("logger", "").startswith("http.log.access"):
                    responses[event["request"]["uri"]] = event["status"]
            assert responses == {
                "/": 404,
                "/observability/traces/otlp/v0": 200,
                "/observability/logs/otlp/v0": 200,
                "/observability/metrics/otlp/v0": 200,
                "/observability/recordings/v0": 202,
            }
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                sessions = browser.get("/api/sessions").json()["sessions"]
                if sessions:
                    session_id = sessions[0]["session_id"]
                    base = f"/api/sessions/{session_id}"
                    recording = browser.get(audio_url(base))
                    if recording.status_code == 200:
                        break
                time.sleep(.05)
            else:
                pytest.fail("The SDK recording never became playable")
            assert recording.content == wav.read_bytes()
            assert "مرحبا" in browser.get(base + "/conversation").text
            assert "outside an active span" in browser.get(base + "/logs").text
            assert "agent_turn" in browser.get(base + "/trace").text
            raw = browser.get(base + "/raw").json()
            assert session_id == deployment_storage_id("upload:sdk-worker", raw["traces"][0]["trace_id_hex"])
            assert httpx2.get(origin + audio_url(base), **client_options).status_code == 401
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        if container:
            _docker("stop", container)
