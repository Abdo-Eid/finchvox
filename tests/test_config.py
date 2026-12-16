import json
from pathlib import Path
from uuid import uuid4

import pytest

from finchvox.cli import main
from finchvox.config import ConfigurationError, resolve_config
from finchvox.recording_store import RecordingStoreMismatch
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for


def test_empty_and_partial_configs_inherit_defaults(tmp_path):
    path = tmp_path / "finchvox.yaml"
    path.write_text("# empty\n", encoding="utf-8")
    defaults, _ = resolve_config()
    assert resolve_config(path)[0] == defaults

    path.write_text("server:\n  http_port: 8080\n", encoding="utf-8")
    partial, sources = resolve_config(path)
    assert partial.version == 1
    assert partial.server.http_port == 8080
    assert partial.server.data_dir == defaults.server.data_dir
    assert partial.collector == defaults.collector
    assert sources["server.http_port"] == "yaml"
    assert sources["server.host"] == "default"


def test_precedence_includes_false_and_resolves_paths_from_their_source(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    path = config_dir / "finchvox.yaml"
    path.write_text(
        "server: {http_port: 8080, data_dir: data}\nrecording_store: {s3: {allow_http: true}}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert resolve_config(path)[0].server.data_dir == config_dir / "data"
    monkeypatch.setenv("FINCHVOX_SERVER__DATA_DIR", "env-data")
    monkeypatch.setenv("FINCHVOX_SERVER__HTTP_PORT", "8181")
    monkeypatch.setenv("FINCHVOX_RECORDING_STORE__S3__ALLOW_HTTP", "false")

    config, sources = resolve_config(path)
    assert config.server.http_port == 8181
    assert config.server.data_dir == tmp_path / "env-data"
    assert config.recording_store.s3.allow_http is False
    assert sources["recording_store.s3.allow_http"] == "environment"

    config, sources = resolve_config(path, overrides={("server", "data_dir"): "cli-data", ("server", "http_port"): 8282})
    assert config.server.http_port == 8282
    assert config.server.data_dir == tmp_path / "cli-data"
    assert sources["server.http_port"] == "cli"


@pytest.mark.parametrize(("text", "error"), [
    ("server: {http_port: 8080, http_port: 8081}", "duplicate YAML key 'http_port'"),
    ("server: {}\nserver: {}", "duplicate YAML key 'server'"),
    ("server: {port: 8080}", "server.port"),
    ("server: {http_port: '8080'}", "server.http_port"),
    ("server: {http_port: 0}", "server.http_port"),
    ("server: {grpc_port: 4317}", "grpc_port was removed"),
    ("server: {host: 'http://localhost'}", "server.host"),
    ("collector: {max_workers: 10}", "collector.max_workers"),
    ("server: {host: 0.0.0.0}", "access.origin is required"),
    ("access: {origin: 'http://192.168.1.20:3000'}", "must use a loopback host"),
    ("shared: {origin: 'https://127.0.0.1:3443'}", "shared section was renamed to access"),
    ("collector: {max_upload_mb: 4097}", "collector.max_upload_mb"),
    ("version: 2", "version"),
    ("version: true", "version"),
    ("recording_store: {local: {root: other}}", "recording_store.local"),
    ("recording_store: {backend: s3}", "dedicated s3.prefix"),
    ("recording_store: {s3: {prefix: path/to/data}}", "recording_store.s3.prefix"),
    ("recording_store: {s3: {endpoint: 'http://localhost:9000'}}", "requires allow_http"),
    ("recording_store: {s3: {allow_http: yes}}", "allow_http"),
    ("recording_store: {s3: {request_timeout_seconds: 2}}", "connect_timeout_seconds"),
    ("recording_store: {stream_min_chunk_kib: 1025}", "stream_min_chunk_kib"),
    ("maintenance: {pending_upload_check_seconds: 0}", "pending_upload_check_seconds"),
    ("maintenance: {pending_upload_max_age_seconds: 60, pending_upload_check_seconds: 120}", "must not exceed"),
    ("maintenance: {compression_interval_seconds: 1}", "compression_interval_seconds"),
    ("[8080]", "expected a YAML mapping"),
])
def test_invalid_config_is_rejected(tmp_path, text, error):
    path = tmp_path / "bad.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=error):
        resolve_config(path)


def test_cli_inspection_is_offline_and_redacts_s3_targets(tmp_path, monkeypatch, capsys):
    path = tmp_path / "finchvox.yaml"
    path.write_text(
        "server: {data_dir: missing}\n"
        "recording_store:\n  backend: s3\n"
        "  s3: {bucket: private-bucket, prefix: private-prefix, endpoint: 'https://private.example'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-credential")
    main(["config", "validate", "--config", str(path)])
    assert "valid" in capsys.readouterr().out
    main(["config", "show", "--config", str(path), "--port", "8080"])
    output = capsys.readouterr().out
    assert not any(value in output for value in ("secret-credential", "private-bucket", "private-prefix", "private.example"))
    display = json.loads(output)
    assert display["config"]["server"]["http_port"] == 8080
    assert display["sources"]["server.http_port"] == "cli"
    assert display["config"]["recording_store"]["s3"]["endpoint"] == "<redacted>"
    assert not (tmp_path / "missing").exists()


def test_cli_error_does_not_echo_endpoint_credentials(tmp_path, capsys):
    path = tmp_path / "finchvox.yaml"
    path.write_text(
        "recording_store: {s3: {endpoint: 'https://user:secret@example.com'}}\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="endpoint.*without credentials") as exit_info:
        main(["config", "show", "--config", str(path)])
    assert "user:secret" not in str(exit_info.value)
    assert not capsys.readouterr().out


@pytest.mark.parametrize(("access", "error"), [
    (("first_admin: operator\n  first_admin_password: a long enough password\n"
      "  first_admin_password_file: secret"), "not both"),
    ("first_admin_password: a long enough password", "needs access.first_admin"),
    ("first_admin: operator", "needs access.first_admin_password or"),
])
def test_first_admin_settings_must_be_complete(tmp_path, access, error):
    path = tmp_path / "finchvox.yaml"
    path.write_text(f"access:\n  {access}\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=error):
        resolve_config(path)


def test_first_admin_password_file_is_relative_to_the_yaml_and_the_password_never_shown(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    path = config_dir / "finchvox.yaml"
    path.write_text("access:\n  first_admin: operator\n  first_admin_password_file: secrets/admin\n", encoding="utf-8")
    assert resolve_config(path)[0].access.first_admin_password_file == str((config_dir / "secrets/admin").resolve())

    monkeypatch.setenv("FINCHVOX_ACCESS__FIRST_ADMIN", "operator")
    monkeypatch.setenv("FINCHVOX_ACCESS__FIRST_ADMIN_PASSWORD", "a synthetic admin password")
    main(["config", "show"])
    shown = capsys.readouterr().out
    assert "a synthetic admin password" not in shown
    assert json.loads(shown)["config"]["access"]["first_admin_password"] == "<redacted>"


def test_old_shared_environment_variables_name_their_replacement(monkeypatch):
    monkeypatch.setenv("FINCHVOX_SHARED__ORIGIN", "https://127.0.0.1:3443")
    with pytest.raises(ConfigurationError, match="renamed to FINCHVOX_ACCESS__ORIGIN"):
        resolve_config()


def test_s3_endpoint_cannot_be_overridden_by_obstore_environment(tmp_path, monkeypatch):
    path = tmp_path / "finchvox.yaml"
    path.write_text("recording_store: {backend: s3, s3: {bucket: my-bucket, prefix: finchvox}}", encoding="utf-8")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://other.example")
    with pytest.raises(ConfigurationError, match="Unset AWS_ENDPOINT_URL_S3"):
        resolve_config(path)


def test_documented_reference_matches_model_defaults(tmp_path):
    docs = Path(__file__).resolve().parents[1] / "docs-site/src/content/docs/reference/settings.md"
    reference = docs.read_text(encoding="utf-8").split("## Configuration reference", 1)[1]
    path = tmp_path / "reference.yaml"
    path.write_text(reference.split("```yaml\n", 1)[1].split("```", 1)[0], encoding="utf-8")
    assert resolve_config(path)[0] == resolve_config()[0]


def test_start_uses_configuration_and_no_longer_accepts_storage_flags(tmp_path, monkeypatch):
    expected, _ = resolve_config(overrides={("server", "data_dir"): tmp_path, ("server", "http_port"): 8080})
    calls = []

    class Server:
        def __init__(self, *, config):
            calls.append(config)

        def run(self):
            calls.append("started")

    class Accounts:
        @staticmethod
        def setup_code():
            return None

    Server.origin = "http://127.0.0.1:8080"
    Server.first_admin_created = False
    Server.accounts = Accounts()
    monkeypatch.setattr("finchvox.cli.UnifiedServer", Server)
    main(["start", "--data-dir", str(tmp_path), "--port", "8080"])
    assert calls == [expected, "started"]
    with pytest.raises(SystemExit) as code:
        main(["start", "--recordings-backend", "s3"])
    assert code.value.code == 2


def test_configured_s3_backend_preserves_binding_and_hides_settings(tmp_path, monkeypatch, s3_bucket, s3_environment):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", s3_environment["access_key_id"])
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", s3_environment["secret_access_key"])
    path = tmp_path / "finchvox.yaml"
    prefix = f"config-{uuid4().hex}"
    path.write_text(
        f"server: {{data_dir: data}}\nrecording_store:\n  backend: s3\n  stream_min_chunk_kib: 23\n"
        f"  s3:\n    bucket: {s3_bucket}\n    prefix: {prefix}\n"
        f"    endpoint: {s3_environment['endpoint']}\n    region: {s3_environment['region']}\n"
        f"    allow_http: {str(s3_environment['allow_http']).lower()}\n    request_timeout_seconds: 45\n",
        encoding="utf-8",
    )
    config, _ = resolve_config(path)
    server = UnifiedServer(config=config)
    try:
        with client_for(server) as client:
            response = client.get("/api/settings/server")
            assert response.is_success
            assert prefix not in response.text
            assert "recording_store" not in response.json()
        assert server.capture.store.stream_min_chunk_bytes == 23 * 1024
        assert server.capture.store.identity["prefix"] == prefix
    finally:
        server.capture.store.delete_prefix("")

    local, _ = resolve_config(overrides={("server", "data_dir"): config.server.data_dir})
    with pytest.raises(RecordingStoreMismatch, match="bound to a different recording store"):
        UnifiedServer(config=local)
