import io
import json
import re
import secrets
import time
import wave
from contextlib import closing
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)

from finchvox.call_catalog import deployment_storage_id
from finchvox.cli import main
from finchvox.config import AccessSettings, FinchvoxConfig
from finchvox.server import UnifiedServer
from finchvox.shared_accounts import proof_challenge
from finchvox.shared_routes import AuditLog
from tests.auth_helpers import audio_url, issued
from tests.test_livekit_recording_upload import JOB_ID, OTHER_TRACE_ID, TRACE_ID, header

ORIGIN = "https://127.0.0.1:3443"
ORIGIN_HEADER = {"Origin": ORIGIN}
PASSWORD = "test call replay password"
QUERY = {"dataset": "calls", "from": "1970-01-01T00:00:00Z", "to": "1970-01-02T00:00:00Z", "limit": 1}


def server_at(path):
    return UnifiedServer(data_dir=path, config=FinchvoxConfig(access=AccessSettings(
        origin=ORIGIN, tls_certificate="configured.pem", tls_private_key="configured.key",
    )))


def post(http, route, **data):
    return http.post(route, data=data, headers=ORIGIN_HEADER, follow_redirects=False)


def signin(client, name, password=PASSWORD):
    return post(client, "/auth/sign-in", username=name, password=password)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def timing_session(client):
    verifier = secrets.token_urlsafe(32)
    params = {"port": "12345", "state": secrets.token_urlsafe(32), "challenge": proof_challenge(verifier)}
    assert client.get("/auth/cli", params=params).status_code == 200
    response = post(client, "/auth/cli", **params)
    assert response.status_code == 303
    callback = urlsplit(response.headers["location"])
    assert (callback.scheme, callback.netloc, callback.path) == ("http", "127.0.0.1:12345", "/callback")
    code = parse_qs(callback.query)["code"][0]
    body = {"code": code, "verifier": verifier}
    assert client.post("/auth/cli/exchange", json={**body, "verifier": secrets.token_urlsafe(32)}).status_code == 400
    response = client.post("/auth/cli/exchange", json=body)
    assert response.status_code == 200
    assert client.post("/auth/cli/exchange", json=body).status_code == 400
    return bearer(response.json()["token"])


@pytest.fixture
def shared(tmp_path):
    server = server_at(tmp_path)
    with TestClient(server.app, base_url=ORIGIN, follow_redirects=False) as operator:
        assert operator.get("/").headers["location"] == "/auth/setup"
        setup_code = server.accounts.setup_code()
        details = {"username": "operator", "password": PASSWORD, "code": setup_code}
        assert operator.post("/auth/setup", data=details).status_code == 403
        assert post(operator, "/auth/setup", **{**details, "code": "unknown"}).status_code == 400
        assert post(operator, "/auth/setup", **details).status_code == 303
        assert post(operator, "/auth/setup", **details).status_code == 400
        assert signin(operator, "operator").status_code == 303
        yield server, operator


def invite(operator, name):
    response = post(operator, "/settings/team", action="invite", username=name)
    assert response.status_code == 200
    assert "Invited" in response.text
    return issued(response.text, "/auth/invite?code=")


def join(operator, teammate, name):
    code = invite(operator, name)
    assert post(teammate, "/auth/invite", code=code, password=PASSWORD).status_code == 303
    assert post(teammate, "/auth/invite", code=code, password=PASSWORD).status_code == 400
    assert signin(teammate, name).status_code == 303


def test_failed_sign_ins_slow_only_the_account_they_target(shared):
    server, operator = shared
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as stranger:
        # Wrong passwords for many other names, real or made up, never block the operator:
        # more than the old limit of 40 a minute for the whole server.
        for name in ["teammate", "Operator2", "not a valid name!", *(f"guess{n}" for n in range(42))]:
            assert signin(stranger, name, "wrong password for testing").status_code == 400
        assert signin(stranger, "operator").status_code == 303

        # Ten failures for one account slow that account only, whatever its spelling.
        for _ in range(10):
            assert signin(stranger, "operator", "wrong password for testing").status_code == 400
        assert signin(stranger, " OPERATOR ").status_code == 429
        assert signin(stranger, "guess0", "wrong password for testing").status_code == 400
        # Signed-in sessions keep working.
        assert operator.get("/api/sessions").status_code == 200


def preset_admin_server(path, **access):
    return UnifiedServer(data_dir=path / "data", config=FinchvoxConfig(access=AccessSettings(
        origin=ORIGIN, tls_certificate="configured.pem", tls_private_key="configured.key", **access,
    )))


def test_a_configured_first_admin_replaces_the_setup_code(tmp_path):
    secret = tmp_path / "admin-password"
    secret.write_text(PASSWORD + "\n", encoding="utf-8")  # As `echo` writes it: the line break is dropped.
    server = preset_admin_server(tmp_path, first_admin="Operator", first_admin_password_file=str(secret))
    assert server.first_admin_created
    assert server.accounts.setup_code() is None
    with TestClient(server.app, base_url=ORIGIN, follow_redirects=False) as client:
        assert client.get("/auth/setup").headers["location"] == "/auth/sign-in"
        assert signin(client, "operator").status_code == 303
        assert post(client, "/settings/team", action="invite", username="teammate").status_code == 200

    # Once an account exists the settings change nothing: the file can be deleted,
    # and another name or password creates nobody and resets nothing.
    secret.unlink()
    again = preset_admin_server(tmp_path, first_admin="intruder", first_admin_password="another long password")
    assert not again.first_admin_created
    with TestClient(again.app, base_url=ORIGIN, follow_redirects=False) as client:
        assert signin(client, "intruder", "another long password").status_code == 400
        assert signin(client, "operator").status_code == 303


@pytest.mark.parametrize(("access", "error"), [
    ({"first_admin_password_file": "missing-file"}, "first_admin_password_file: can't read"),
    ({"first_admin_password": "too short"}, "first_admin: Use a password of 15 to 128 characters"),
])
def test_a_bad_configured_first_admin_stops_startup(tmp_path, access, error):
    with pytest.raises(ValueError, match=error):
        preset_admin_server(tmp_path, first_admin="operator", **{
            key: str(tmp_path / value) if key.endswith("_file") else value for key, value in access.items()
        })


def test_failed_sign_ins_forget_old_failures_and_bound_memory(monkeypatch):
    from finchvox import shared_routes

    clock = [1000.0]
    monkeypatch.setattr(shared_routes.time, "monotonic", lambda: clock[0])
    limits = shared_routes.FailedSignIns(limit=2, window=60, tracked=3)
    limits.attempt("ahmed")
    limits.attempt("ahmed")
    with pytest.raises(shared_routes.HTTPException):
        limits.attempt("ahmed")
    clock[0] += 61  # A minute later the attempts no longer count.
    limits.attempt("ahmed")
    limits.succeeded("ahmed")  # A correct password clears them.
    assert "ahmed" not in limits.failures
    for name in ("a", "b", "c", "d"):
        limits.attempt(name)
    assert list(limits.failures) == ["b", "c", "d"]


def test_attempts_sent_together_cannot_slip_under_the_limit():
    from concurrent.futures import ThreadPoolExecutor

    from finchvox import shared_routes

    limits = shared_routes.FailedSignIns(limit=10)

    def try_once(_):
        try:
            limits.attempt("operator")
        except shared_routes.HTTPException:
            return 429
        return 400

    with ThreadPoolExecutor(max_workers=30) as pool:
        statuses = list(pool.map(try_once, range(30)))
    assert statuses.count(400) == 10
    assert statuses.count(429) == 20


def test_account_recovery_and_revocation(shared):
    server, operator = shared
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as teammate:
        join(operator, teammate, "maya")
        timing = timing_session(teammate)
        assert teammate.get("/api/access").json() == {"operator": False}
        assert teammate.get("/settings/team").status_code == 403
        assert teammate.post("/auth/cli/logout", headers=timing).status_code == 200
        assert teammate.get("/api/v1/catalog", headers=timing).status_code == 401
        assert teammate.get("/").status_code == 200
        timing = timing_session(teammate)
        response = post(operator, "/settings/team", action="reset", username="maya")
        code = issued(response.text, "/auth/reset?code=")
        new_password = "new test call replay password"
        assert post(teammate, "/auth/reset", code=code, password=new_password).status_code == 303
        assert teammate.get("/api/sessions").status_code == 401
        assert teammate.get("/api/v1/catalog", headers=timing).status_code == 401
        assert signin(teammate, "maya", new_password).status_code == 303
        timing = timing_session(teammate)
        script = post(teammate, "/settings/assistants", action="create", name="Test script",
                      access="numbers", client="script", form_id=secrets.token_hex(16))
        assert script.status_code == 200
        script_headers = bearer(issued(script.text))
        assert teammate.get("/api/v1/catalog", headers=script_headers).status_code == 200
        assert post(operator, "/settings/team", username="maya", action="remove").status_code == 303
        assert teammate.get("/api/sessions").status_code == 401
        assert teammate.get("/api/v1/catalog", headers=timing).status_code == 401
        assert teammate.get("/api/v1/catalog", headers=script_headers).status_code == 401


def team_row(page, name):
    """The <li> for one listed person or deployment on the Team page."""
    match = re.search(rf'<li><span class="account-name">{re.escape(name)}</span>.*?</li>', page, re.DOTALL)
    assert match, f"{name} is not listed"
    return match[0]


def test_team_page_acts_on_listed_rows_without_typing_names(shared):
    _, operator = shared
    invite(operator, "maya")
    page = operator.get("/settings/team").text
    owner = team_row(page, "operator")
    assert "Reset password" in owner and 'value="remove"' not in owner
    pending = team_row(page, "maya")
    assert "Invited" in pending and "New invite link" in pending
    assert 'value="remove"' in pending and "data-confirm=" in pending
    assert '<input type="hidden" name="username" value="maya">' in pending

    added = post(operator, "/settings/team", action="add-uploader", username="production")
    assert added.status_code == 200 and "/ingest/livekit/" in added.text
    row = team_row(added.text, "production")
    assert 'value="issue-uploader"' in row and 'value="revoke-uploader"' in row
    # The add form never replaces a listed credential; the row's button does.
    again = post(operator, "/settings/team", action="add-uploader", username="production")
    assert again.status_code == 400 and "Use New key on its row" in again.text


def test_account_pages_escape_values_from_the_link(shared):
    server, _ = shared
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as visitor:
        page = visitor.get("/auth/invite", params={"code": '"><script>alert(1)</script>'}).text
    assert "<script>alert" not in page
    assert 'value="&#34;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"' in page


def traces(uploader, trace_id=TRACE_ID, *, name="agent_session", job=JOB_ID, span_id=b"x" * 8):
    request = ExportTraceServiceRequest()
    span = request.resource_spans.add().scope_spans.add().spans.add(
        trace_id=bytes.fromhex(trace_id), span_id=span_id, name=name,
        start_time_unix_nano=1_000_000_000, end_time_unix_nano=5_000_000_000,
    )
    if job:
        span.attributes.add(key="job_id").value.string_value = job
    response = uploader[0].post("/ingest/otlp/v1/traces", content=request.SerializeToString(), headers=uploader[1])
    assert response.status_code == 200
    return ExportTraceServiceResponse.FromString(response.content)


def recording(uploader, marker):
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(marker * 8000)
    return uploader[0].post("/ingest/livekit/observability/recordings/v0", headers=uploader[1], files={
        "header": ("header.binpb", header(audio_start=1), "application/protobuf"),
        "chat_history": ("history.json", json.dumps({"items": [
            {"type": "message", "role": "user", "content": [marker.decode()], "created_at": 2},
        ]}), "application/json"),
        "audio": ("call.wav", output.getvalue(), "audio/wav"),
    }), output.getvalue()


def wait_for_replay(client, session_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = client.get(f"/api/v1/sessions/{session_id}/audio")
        if result.status_code == 200:
            return result.content
        assert result.status_code == 404
        time.sleep(.025)
    pytest.fail("Recording did not attach")


def test_permissions_namespacing_and_delete(shared):
    server, operator = shared
    with (
        closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as teammate,
        closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as uploader,
    ):
        join(operator, teammate, "maya")
        timing = timing_session(teammate)
        other_timing = timing_session(teammate)
        a = (uploader, bearer(server.accounts.deployment("worker-a")))
        b = (uploader, bearer(server.accounts.deployment("worker-b")))
        routes = [f"/ingest/livekit/observability/{path}" for path in (
            "traces/otlp/v0", "logs/otlp/v0", "metrics/otlp/v0", "recordings/v0",
        )] + [f"/ingest/otlp/v1/{signal}" for signal in ("traces", "logs", "metrics")]
        for route in routes:
            assert uploader.post(route).status_code == 401
            assert uploader.post(route, headers=timing).status_code == 401
        for method, route in (
            ("GET", "/ingest/v1/whoami"), ("PUT", f"/ingest/v1/calls/{TRACE_ID}/environment"),
            ("PUT", f"/ingest/v1/calls/{TRACE_ID}/recording"),
            ("PUT", f"/ingest/v1/calls/{TRACE_ID}/recording/parts/0"),
            ("POST", f"/ingest/v1/calls/{TRACE_ID}/recording/complete"),
            ("POST", "/ingest/v1/livekit/session-report"),
        ):
            assert uploader.request(method, route).status_code == 401
            assert uploader.request(method, route, headers=timing).status_code == 401
        first, first_audio = recording(a, b"A")
        second, second_audio = recording(b, b"B")
        assert first.status_code == second.status_code == 202
        logs = ExportLogsServiceRequest()
        log = logs.resource_logs.add().scope_logs.add().log_records.add(time_unix_nano=2_000_000_000)
        log.attributes.add(key="job_id").value.string_value = JOB_ID
        log.body.string_value = "late match log"
        for _, headers in (a, b):
            assert uploader.post("/ingest/otlp/v1/logs", content=logs.SerializeToString(), headers=headers).is_success
        metrics = ExportMetricsServiceRequest()
        metrics.resource_metrics.add().scope_metrics.add().metrics.add(name="measure").gauge.data_points.add(as_int=1)
        response = uploader.post("/ingest/otlp/v1/metrics", content=metrics.SerializeToString(), headers=b[1])
        assert ExportMetricsServiceResponse.FromString(response.content).partial_success.rejected_data_points == 1
        traces(a, OTHER_TRACE_ID, name="shutdown", job=None)
        assert not traces(a).partial_success.rejected_spans
        traces(a, OTHER_TRACE_ID, name="shutdown", span_id=b"y" * 8)
        assert not traces(b).partial_success.rejected_spans
        first_id = deployment_storage_id("upload:worker-a", TRACE_ID)
        second_id = deployment_storage_id("upload:worker-b", TRACE_ID)
        first_url = f"/api/sessions/{first_id}"
        second_url = f"/api/sessions/{second_id}"
        assert wait_for_replay(teammate, first_id) == first_audio
        assert wait_for_replay(teammate, second_id) == second_audio
        assert teammate.get(second_url + "/logs").json()["total_count"] == 1
        assert "B" in teammate.get(second_url + "/conversation").text
        assert teammate.get(audio_url(first_url), headers={"Range": "bytes=0-7"}).status_code == 206
        for path in (*(first_url + suffix for suffix in ("/trace", "/raw", "/audio/status", "/download", "/environment")),
                     audio_url(first_url)):
            for headers in ({}, a[1], bearer("invalid")):
                assert uploader.get(path, headers=headers).status_code == 401
            # A valid timing credential is known but can't read content: 403, not 401.
            assert uploader.get(path, headers=timing).status_code == 403
            assert uploader.head(audio_url(first_url), headers=timing).status_code == 403
        assert uploader.get(f"/sessions/{first_id}", headers=timing).status_code == 303
        for removed in ("/docs", "/redoc", "/collector/health", f"/collector/audio/{TRACE_ID}/chunks"):
            assert operator.get(removed).status_code == 404
        for removed in ("/observability/traces/otlp/v0", f"/collector/audio/{TRACE_ID}/chunk", "/collector/livekit/report"):
            assert uploader.post(removed, headers=a[1]).status_code == 404
        assert operator.get("/openapi.json").status_code == 200
        assert uploader.get("/openapi.json", headers=a[1]).status_code == 303
        assert "data_dir" not in teammate.get("/api/sessions").json()
        assert teammate.get("/api/sessions").json() == operator.get("/api/sessions").json()
        exported = operator.get(first_url + "/download")
        assert exported.status_code == 200
        assert operator.post("/api/sessions/upload", headers=ORIGIN_HEADER, files={
            "file": ("synthetic.zip", exported.content, "application/zip"),
        }).is_success
        page = teammate.post("/api/v1/query", json=QUERY, headers=timing)
        assert page.status_code == 200
        cursor = page.json()["next_cursor"]
        assert cursor
        assert teammate.post("/api/v1/query", json={**QUERY, "cursor": cursor}, headers=other_timing).status_code == 400
        assert teammate.delete(first_url, headers=ORIGIN_HEADER).status_code == 403
        assert operator.delete(first_url, headers={"Origin": "https://other.invalid"}).status_code == 403
        assert operator.delete(first_url, headers=ORIGIN_HEADER).status_code in {202, 204}
        assert teammate.get(first_url + "/trace").status_code == 404
        assert teammate.get(audio_url(first_url)).status_code == 404
        assert teammate.post("/api/v1/query", json={**QUERY, "cursor": cursor}, headers=timing).status_code == 409
        assert recording(a, b"A")[0].status_code == 400
        assert teammate.get(audio_url(second_url)).content == second_audio
        server.accounts.deployment("worker-b", revoke=True)
        assert recording(b, b"B")[0].status_code == 401
        audit = "\n".join(path.read_text() for path in server.audit.directory.glob("*.jsonl"))
        assert '"action": "deletion"' in audit
        assert '"action": "timing_query"' in audit
        assert a[1]["Authorization"] not in audit


def test_bootstrap_stays_closed_after_restart_on_either_transport(tmp_path):
    server = server_at(tmp_path)
    with TestClient(server.app, base_url=ORIGIN) as client:
        code = server.accounts.setup_code()
        assert post(client, "/auth/setup", username="operator", password=PASSWORD, code=code).status_code == 303
    # The same store opened over loopback HTTP keeps its accounts and permissions.
    loopback = UnifiedServer(data_dir=tmp_path, port=3000)
    with TestClient(loopback.app, base_url="http://127.0.0.1:3000", follow_redirects=False) as client:
        assert loopback.accounts.setup_code() is None
        assert client.get("/").headers["location"].startswith("/auth/sign-in")
        assert client.get("/api/sessions").status_code == 401
        response = client.post("/auth/sign-in", data={"username": "operator", "password": PASSWORD},
                               headers={"Origin": "http://127.0.0.1:3000"}, follow_redirects=False)
        assert response.status_code == 303
        assert "secure" not in response.headers["set-cookie"].lower()
        assert response.headers["set-cookie"].startswith("finchvox=")
    loopback.capture.close()
    restarted = server_at(tmp_path)
    with TestClient(restarted.app, base_url=ORIGIN, follow_redirects=False) as client:
        assert restarted.accounts.setup_code() is None
        assert client.get("/").headers["location"].startswith("/auth/sign-in")
        assert signin(client, "operator").status_code == 303


def test_start_validates_tls_before_claiming_a_data_directory(tmp_path):
    config = tmp_path / "access.yaml"
    config.write_text(f"""
server:
  data_dir: ./data
access:
  origin: {ORIGIN}
  tls_certificate: missing.pem
  tls_private_key: missing.key
""", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["start", "--config", str(config)])
    assert not (tmp_path / "data").exists()


def test_imported_zip_and_late_uploads_share_list_without_sharing_identity(shared):
    server, operator = shared
    archive = io.BytesIO()
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("imported/trace_imported.jsonl", json.dumps({
            "name": "agent_session", "span_id_hex": "22" * 8, "trace_id_hex": TRACE_ID,
            "start_time_unix_nano": 1_000_000_000,
            "attributes": [{"key": "job_id", "value": {"stringValue": JOB_ID}}],
        }) + "\n")
    assert operator.post("/api/sessions/upload", headers=ORIGIN_HEADER, files={
        "file": ("imported.zip", archive.getvalue(), "application/zip"),
    }).status_code == 200
    with (
        closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as first,
        closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as second,
        closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as uploader,
    ):
        join(operator, first, "first")
        join(operator, second, "second")
        a = (uploader, bearer(server.accounts.deployment("first")))
        b = (uploader, bearer(server.accounts.deployment("second")))
        assert recording(b, b"B")[0].status_code == 202
        assert recording(a, b"A")[0].status_code == 202
        traces(a)
        first_id = deployment_storage_id("upload:first", TRACE_ID)
        second_id = deployment_storage_id("upload:second", TRACE_ID)
        wait_for_replay(first, first_id)
        assert first.get("/api/sessions").json() == second.get("/api/sessions").json()
        assert first.get("/api/sessions/imported/trace").is_success
        assert operator.delete(f"/api/sessions/{first_id}", headers=ORIGIN_HEADER).status_code in {202, 204}
        traces(b, OTHER_TRACE_ID, name="shutdown", job=None)
        traces(b, OTHER_TRACE_ID, name="shutdown", span_id=b"y" * 8)
        traces(b)
        assert wait_for_replay(second, second_id) != b""
        assert first.get(f"/sessions/{second_id}").is_success
        assert first.get(f"/api/sessions/{first_id}/trace").status_code == 404
        assert first.get("/api/sessions/imported/trace").is_success


def test_expired_invite_and_restored_credential_reset(shared):
    server, operator = shared
    code = invite(operator, "maya")
    with server.capture.write():
        server.capture.db.execute("UPDATE shared.credentials SET expires = 0 WHERE purpose = 'invite'")
    assert post(operator, "/auth/invite", code=code, password=PASSWORD).status_code == 400
    timing = timing_session(operator)
    deployment = server.accounts.deployment("worker")
    server.accounts.reset_restored_access()
    assert operator.get("/api/sessions").status_code == 401
    assert operator.get("/api/v1/catalog", headers=timing).status_code == 401
    assert operator.post("/ingest/otlp/v1/logs", headers=bearer(deployment)).status_code == 401
    assert signin(operator, "operator").status_code == 400
    assert server.accounts.setup_code() is None
    recovery = server.accounts.link("reset", "operator", operator_only=True)
    assert post(operator, "/auth/reset", code=recovery, password=PASSWORD).status_code == 303
    assert signin(operator, "operator").status_code == 303


def wav(marker: bytes) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(marker * 800)
    return output.getvalue()


def test_livekit_path_credential_replaces_the_sdk_header(shared):
    server, _ = shared
    token = server.accounts.deployment("console")
    # What the LiveKit SDK sends: its own LiveKit JWT, which Finchvox must ignore.
    livekit_jwt = bearer("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhZ2VudCJ9.signature")
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as sdk:
        for path in ("traces/otlp/v0", "logs/otlp/v0", "metrics/otlp/v0"):
            accepted = sdk.post(f"/ingest/livekit/{token}/observability/{path}", content=b"", headers=livekit_jwt)
            assert accepted.status_code == 200, accepted.text
            assert sdk.post(f"/ingest/livekit/observability/{path}", headers=livekit_jwt).status_code == 401
            for wrong in ("x" * 43, "", "short"):
                assert sdk.post(f"/ingest/livekit/{wrong}/observability/{path}").status_code == 401
        response, _ = recording((sdk, livekit_jwt), b"L")
        assert response.status_code == 401
        sdk_upload = sdk.post(f"/ingest/livekit/{token}/observability/recordings/v0", headers=livekit_jwt, files={
            "header": ("header.binpb", header(audio_start=1), "application/protobuf"),
        })
        assert sdk_upload.status_code == 202, sdk_upload.text
        assert sdk.get("/ingest/v1/whoami", headers=bearer(token)).json() == {"deployment": "console"}
    audit = "\n".join(path.read_text() for path in server.audit.directory.glob("*.jsonl"))
    assert token not in audit


def test_call_artifacts_stay_with_the_deployment_that_sent_them(shared):
    server, operator = shared
    a, b = bearer(server.accounts.deployment("bot-a")), bearer(server.accounts.deployment("bot-b"))
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as uploader:
        for headers, marker in ((a, "a"), (b, "b")):
            traces((uploader, headers), job=None, name="pipeline")
            response = uploader.put(f"/ingest/v1/calls/{TRACE_ID}/environment", headers=headers,
                                    json={"os": {"system": marker}})
            assert response.status_code == 204
        part = uploader.put(f"/ingest/v1/calls/{TRACE_ID}/recording/parts/0", headers=a, files={
            "audio": ("part.wav", wav(b"\x01\x00"), "audio/wav"),
            "metadata": (None, json.dumps({"timestamp": "20260101_000000", "sample_rate": 8000, "num_channels": 1})),
        })
        assert part.status_code == 204, part.text
        assert uploader.put(f"/ingest/v1/calls/{'z' * 32}/recording/parts/0", headers=a, files={
            "audio": ("part.wav", wav(b"\x01\x00"), "audio/wav"), "metadata": (None, "{}"),
        }).status_code == 400
        assert uploader.post(f"/ingest/v1/calls/{TRACE_ID}/recording/complete", headers=b).status_code == 204
    first, second = (deployment_storage_id(f"upload:{name}", TRACE_ID) for name in ("bot-a", "bot-b"))
    assert operator.get(f"/api/sessions/{first}/environment").json()["os"] == {"system": "a"}
    assert operator.get(f"/api/sessions/{second}/environment").json()["os"] == {"system": "b"}
    assert server.sessions.audio_chunks(first)
    assert server.sessions.audio_chunks(second) is None
    assert operator.delete(f"/api/sessions/{first}", headers=ORIGIN_HEADER).status_code in {202, 204}
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as uploader:
        late = uploader.put(f"/ingest/v1/calls/{TRACE_ID}/environment", headers=a, json={})
        assert late.status_code == 404
        assert uploader.put(f"/ingest/v1/calls/{TRACE_ID}/environment", headers=b, json={}).status_code == 204


def test_setup_link_signs_in_and_connect_page_never_replaces_a_credential_by_accident(tmp_path):
    server = server_at(tmp_path)
    code = server.accounts.setup_code()
    with TestClient(server.app, base_url=ORIGIN, follow_redirects=False) as browser:
        # The link printed by `finchvox start` fills the code in.
        assert f'value="{code}"' in browser.get(f"/auth/setup?code={code}").text
        created = post(browser, "/auth/setup", username="operator", password=PASSWORD, code=code)
        assert created.status_code == 303
        assert created.headers["location"] == "/settings/connect"
        assert browser.get("/api/sessions").status_code == 200  # signed in without a second form

        page = browser.get("/settings/connect").text
        assert "Create key" in page and "Waiting for your first call" in page
        first = post(browser, "/settings/connect", action="create")
        token = issued(first.text, "/ingest/livekit/")
        assert server.accounts.identify(token, "upload").name == "my-agent"
        # A second click or a resubmitted form keeps the credential already in use.
        again = post(browser, "/settings/connect", action="create")
        assert "already has a key" in again.text and "/ingest/livekit/" not in again.text
        assert server.accounts.identify(token, "upload") is not None
        replaced = post(browser, "/settings/connect", action="replace")
        assert server.accounts.identify(token, "upload") is None
        assert "/ingest/livekit/" in replaced.text
        assert post(browser, "/settings/connect", action="other").status_code == 400

        # A teammate's invite signs them in too; a reset sends them to sign in.
        invite_code = invite(browser, "maya")
        with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as teammate:
            joined = post(teammate, "/auth/invite", code=invite_code, password=PASSWORD)
            assert joined.status_code == 303 and joined.headers["location"] == "/"
            assert teammate.get("/api/sessions").status_code == 200
            assert teammate.get("/settings/connect").status_code == 403
            reset = post(browser, "/settings/team", action="reset", username="maya")
            reset_code = issued(reset.text, "/auth/reset?code=")
            done = post(teammate, "/auth/reset", code=reset_code, password="new " + PASSWORD)
            assert done.headers["location"] == "/auth/sign-in"
            assert teammate.get("/api/sessions").status_code == 401
    audit = "\n".join(path.read_text() for path in server.audit.directory.glob("*.jsonl"))
    assert audit.count('"action": "sign_in"') >= 2  # setup and the invite


def test_reading_a_call_through_the_api_is_audited_once_per_window(shared, monkeypatch):
    server, operator = shared
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as uploader:
        traces((uploader, bearer(server.accounts.deployment("bot-a"))), job=None, name="pipeline")
    call = deployment_storage_id("upload:bot-a", TRACE_ID)

    def entries(name):
        lines = [json.loads(line) for path in sorted(server.audit.directory.glob("*.jsonl"))
                 for line in path.read_text().splitlines()]
        return [(entry["action"], entry["call_id"]) for entry in lines
                if entry["identity"] == name and entry["action"] in {"content_read", "replay_open"}]

    # An agent reading through the API: several content routes, one line.
    for route in ("trace", "raw", "logs", "conversation"):
        assert operator.get(f"/api/sessions/{call}/{route}").status_code == 200
    for route in ("transcript", "exchanges"):
        assert operator.get(f"/api/v1/sessions/{call}/{route}").status_code == 200
    operator.get(f"/api/sessions/{call}/metrics")  # timing only, not content
    assert entries("operator") == [("content_read", call)]

    # A person opening the replay page: the open is the record, and the page's
    # own content requests add nothing.
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as teammate:
        join(operator, teammate, "maya")
        assert teammate.get(f"/sessions/{call}").status_code == 200
        assert teammate.get(f"/api/sessions/{call}/trace").status_code == 200
        assert entries("maya") == [("replay_open", call)]

    # After the window, the next read is recorded again.
    monkeypatch.setattr("finchvox.shared_routes.CONTENT_READ_WINDOW_SECONDS", 0)
    operator.get(f"/api/sessions/{call}/logs")
    assert entries("operator") == [("content_read", call), ("content_read", call)]


def test_content_key_reads_calls_like_its_owner_and_nothing_else(shared):
    server, operator = shared
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as uploader:
        traces((uploader, bearer(server.accounts.deployment("bot-a"))), job=None, name="pipeline")
    call = deployment_storage_id("upload:bot-a", TRACE_ID)
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as teammate:
        join(operator, teammate, "maya")
        page = post(teammate, "/settings/assistants", action="create", name="Maya's test client",
                    access="everything", client="script", form_id=secrets.token_hex(16))
        assert page.status_code == 200 and "Everything" in page.text
        key = bearer(issued(page.text))

    # Even the operator's own key reads as a teammate, never with operator rights.
    operator_key = bearer(issued(post(operator, "/settings/assistants", action="create", name="Operator client",
                                     access="everything", client="script", form_id=secrets.token_hex(16)).text))
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as agent:
        assert agent.get("/api/access", headers=operator_key).json() == {"operator": False}
        assert agent.get("/api/settings/server", headers=operator_key).status_code == 401

    # No cookie and no Origin header: just the key, as an AI agent would call.
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as agent:
        assert agent.get("/api/sessions", headers=key).status_code == 200
        for route in ("conversation", "trace", "logs", "audio/status", "download"):
            assert agent.get(f"/api/sessions/{call}/{route}", headers=key).status_code == 200, route
        # The stable reads of one call's content, under /api/v1.
        for route in ("transcript", "exchanges"):
            assert agent.get(f"/api/v1/sessions/{call}/{route}", headers=key).status_code == 200, route
        # The same key asks questions across calls: one key for an analyst agent.
        assert agent.get("/api/v1/catalog", headers=key).status_code == 200
        question = agent.post("/api/v1/query", headers=key, json={**QUERY, "metrics": [{"function": "count"}]})
        assert question.status_code == 200, question.text
        assert agent.get(f"/api/v1/sessions/{call}/spans", headers=key).status_code in (200, 404)
        assert agent.get("/api/v1/catalog", headers=operator_key).status_code == 200
        # Not a browser session, not an operator.
        assert agent.get(f"/sessions/{call}", headers=key).status_code == 303
        assert agent.get("/api/settings/server", headers=key).status_code == 401
        assert agent.delete(f"/api/sessions/{call}", headers={**key, **ORIGIN_HEADER}).status_code == 401
        # It can't make keys or invite anyone, even with a same-origin header.
        assert agent.post("/settings/assistants", data={"action": "create", "name": "Denied",
                                                      "access": "everything", "client": "script"},
                          headers={**key, **ORIGIN_HEADER}).status_code == 401
        assert agent.post("/settings/team", data={"action": "invite", "username": "bot"},
                          headers={**key, **ORIGIN_HEADER}).status_code == 401

    lines = [json.loads(line) for path in server.audit.directory.glob("*.jsonl")
             for line in path.read_text().splitlines()]
    assert {(entry["identity"], entry["action"]) for entry in lines if entry["call_id"] == call} >= {
        ("maya (content key)", "content_read"), ("maya (content key)", "zip_download"),
    }
    assert ("maya (content key)", "timing_query") in {(entry["identity"], entry["action"]) for entry in lines}

    # A timing key still reads timings only.
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as script:
        _, timing_key = server.accounts.issue_assistant_key("maya", "Test script", "timing_key")
        timing = bearer(timing_key)
        assert script.get("/api/v1/catalog", headers=timing).status_code == 200
        assert script.get(f"/api/sessions/{call}/conversation", headers=timing).status_code == 403
        # Content under /api/v1 needs a content key, though the analysis routes beside it take a timing key.
        # A valid timing key is refused with 403, so a client doesn't mistake it for a dead key (401).
        upload = bearer(server.accounts.deployment("bot-a"))
        for route in ("transcript", "exchanges", "audio"):
            assert script.get(f"/api/v1/sessions/{call}/{route}", headers=timing).status_code == 403, route
            assert script.get(f"/api/v1/sessions/{call}/{route}", headers=upload).status_code == 401, route
        assert script.head(f"/api/v1/sessions/{call}/audio", headers=timing).status_code == 403

    # Revoking it, or removing the account, ends it at once.
    with closing(TestClient(server.app, base_url=ORIGIN, follow_redirects=False)) as agent:
        assert post(operator, "/settings/team", username="maya", action="remove").status_code == 303
        assert agent.get("/api/sessions", headers=key).status_code == 401


def test_access_log_never_shows_credentials_or_codes():
    import logging

    from finchvox.shared_routes import RedactAccessLog

    token = secrets.token_urlsafe(32)
    lines = []
    for path in (
        f"/ingest/livekit/{token}/observability/traces/otlp/v0",
        f"/ingest/livekit/{token}/unknown",
        f"/auth/invite?code={token}",
        f"/auth/setup?code={token}",
        f"/auth/cli?port=1&state={token}&challenge={token}",
    ):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                   ("127.0.0.1:1", "GET", path, "1.1", 401), None)
        assert RedactAccessLog().filter(record)
        lines.append(record.getMessage())
    assert all(token not in line for line in lines)
    assert "/ingest/livekit/[redacted]/observability/traces/otlp/v0" in lines[0]
    kept = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                             ("127.0.0.1:1", "POST", "/ingest/v1/livekit/session-report", "1.1", 202), None)
    RedactAccessLog().filter(kept)
    assert "/ingest/v1/livekit/session-report" in kept.getMessage()


def test_audit_drops_expired_and_oldest_files_and_reports_write_failure(tmp_path):
    directory = tmp_path / "audit"
    directory.mkdir()
    expired = directory / f"{(datetime.now(UTC).date() - timedelta(days=30)).isoformat()}-00000001.jsonl"
    expired.write_text("expired")
    audit = AuditLog(directory, 1400)
    assert not expired.exists()

    for index in range(30):
        audit.record("operator", "deletion", f"synthetic-{index}", 204)
    logs = list(directory.glob("*.jsonl"))
    assert len(logs) > 1
    assert sum(path.stat().st_size for path in logs) <= 1400
    events = "\n".join(path.read_text() for path in logs)
    assert '"call_id": "synthetic-0"' not in events
    assert '"call_id": "synthetic-29"' in events

    directory.rename(tmp_path / "temporarily-unavailable")
    directory.write_text("This path cannot be opened as a directory.")
    audit.record("operator", "deletion", "new", 204)
    assert audit.failed
