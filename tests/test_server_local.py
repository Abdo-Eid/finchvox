import json
import os
import socket
import sys
from importlib.metadata import PackageNotFoundError
from unittest.mock import Mock

import duckdb
import pytest
from fastapi.testclient import TestClient

import finchvox.__main__ as main_module
import finchvox.cli as cli_module
import finchvox.server_info as server_info_module
from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for

# Captured at import, before conftest's fixture replaces it for each test.
REAL_PORT_CHECK = cli_module._port_is_free

ENTRY_POINTS = [
    pytest.param(cli_module, ["finchvox", "start"], id="finchvox-start"),
    pytest.param(main_module, ["python -m finchvox"], id="python-m-finchvox"),
]


def test_get_version_falls_back_when_package_is_not_installed(monkeypatch):
    def missing_package(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(server_info_module, "version", missing_package)

    assert cli_module.get_version() == "0.0.1"


def test_unified_server_defaults_to_loopback(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    assert server.host == "127.0.0.1"


def mock_server():
    """A stand-in UnifiedServer whose store already has an admin."""
    server = Mock()
    server.return_value.origin = "http://127.0.0.1:3000"
    server.return_value.first_admin_created = False
    server.return_value.accounts.setup_code.return_value = None
    return server


def test_start_prints_a_setup_link_and_opens_it_only_on_a_local_desktop(monkeypatch, capsys):
    server = mock_server()
    server.return_value.accounts.setup_code.return_value = "synthetic-code"
    opened = []
    monkeypatch.setattr(cli_module, "UnifiedServer", server)
    monkeypatch.setattr(cli_module, "_open_when_ready", lambda origin, url: opened.append(url))
    monkeypatch.setattr(cli_module, "running_in_container", lambda: False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    cli_module.main(["start"])
    output = capsys.readouterr().out
    link = "http://127.0.0.1:3000/auth/setup?code=synthetic-code"
    # The Docker smoke test reads the code from this exact line.
    assert "First-admin setup code (valid for one hour): synthetic-code" in output
    assert link in output
    assert opened == [link]

    for blocked in ("container", "ssh", "not a terminal", "network origin"):
        opened.clear()
        in_container, interactive = blocked == "container", blocked != "not a terminal"
        monkeypatch.setattr(cli_module, "running_in_container", lambda value=in_container: value)
        if blocked == "ssh":
            monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 22 10.0.0.1 22")
        monkeypatch.setattr(sys.stdout, "isatty", lambda value=interactive: value)
        server.return_value.origin = "https://192.168.1.20:3443" if blocked == "network origin" else "http://127.0.0.1:3000"
        cli_module.main(["start"])
        assert opened == [], blocked
        monkeypatch.delenv("SSH_CONNECTION", raising=False)


@pytest.mark.parametrize(("message", "pid"), [
    # DuckDB's wording on Windows and on Linux/macOS.
    (('IO Error: Cannot open file "evidence.duckdb": The process cannot access the file because it is being '
      "used by another process.\n\nFile is already open in\nC:\\Python313\\python.exe (PID 23404)"), "23404"),
    (('IO Error: Could not set lock on file "evidence.duckdb": Conflicting lock is held in /usr/bin/python3 '
      "(PID 811)"), "811"),
])
def test_start_explains_a_data_folder_already_in_use(monkeypatch, capsys, tmp_path, message, pid):
    def locked(**kwargs):
        raise duckdb.IOException(message)

    monkeypatch.setattr(cli_module, "UnifiedServer", locked)
    monkeypatch.setattr(cli_module, "_finchvox_answers", lambda origin: True)
    with pytest.raises(SystemExit) as stopped:
        cli_module.main(["start", "--data-dir", str(tmp_path)])
    text = str(stopped.value.code)
    assert text.startswith("Finchvox is already running with this data folder.")
    assert str(tmp_path) in text and f"Process: {pid}" in text and "Open:    http://127.0.0.1:3000" in text
    assert f"Stop-Process -Id {pid}" in text or f"kill {pid}" in text
    assert "give it its own --data-dir and --port" in text
    assert "Traceback" not in capsys.readouterr().err


def test_a_running_server_leaves_its_address_for_a_second_start(monkeypatch, tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    running = tmp_path / cli_module.RUNNING_FILE
    with client_for(server):
        details = json.loads(running.read_text(encoding="utf-8"))
        assert details == {"pid": os.getpid(), "origin": "http://127.0.0.1:3000"}

        # A second start on another port still points at the running one.
        def locked(**kwargs):
            raise duckdb.IOException("IO Error: Could not set lock on file: Conflicting lock is held in python")

        monkeypatch.setattr(cli_module, "UnifiedServer", locked)
        monkeypatch.setattr(cli_module, "_finchvox_answers", lambda origin: origin == "http://127.0.0.1:3000")
        with pytest.raises(SystemExit) as stopped:
            cli_module.main(["start", "--data-dir", str(tmp_path), "--port", "3001"])
        text = str(stopped.value.code)
        assert f"Process: {os.getpid()}" in text and "Open:    http://127.0.0.1:3000" in text
    assert not running.exists()


def test_start_with_a_configured_first_admin_prints_no_setup_code(monkeypatch, capsys):
    server = mock_server()
    server.return_value.first_admin_created = True
    monkeypatch.setattr(cli_module, "UnifiedServer", server)
    monkeypatch.setenv("FINCHVOX_ACCESS__FIRST_ADMIN", "operator")
    monkeypatch.setenv("FINCHVOX_ACCESS__FIRST_ADMIN_PASSWORD", "a synthetic admin password")
    cli_module.main(["start"])
    output = capsys.readouterr().out
    assert "First admin:   operator, created from access.first_admin" in output
    assert "setup code" not in output
    assert "a synthetic admin password" not in output
    server.return_value.accounts.setup_code.assert_not_called()


@pytest.mark.parametrize(("finchvox_there", "expected"), [
    (True, "Another Finchvox is already running at http://127.0.0.1:3000, with a different data folder."),
    (False, "Port 3000 is already in use by another program."),
])
def test_start_on_a_busy_port_stops_before_the_banner(monkeypatch, capsys, finchvox_there, expected):
    server = mock_server()
    server.return_value.accounts.setup_code.return_value = "synthetic-code"
    monkeypatch.setattr(cli_module, "UnifiedServer", server)
    monkeypatch.setattr(cli_module, "_port_is_free", lambda host, port: False)
    monkeypatch.setattr(cli_module, "_finchvox_answers", lambda origin: finchvox_there)
    with pytest.raises(SystemExit) as stopped:
        cli_module.main(["start"])
    assert str(stopped.value.code).startswith(expected)
    assert "finchvox start --port 3001" in str(stopped.value.code)
    # A server that can't listen must not hand out a setup code.
    assert "synthetic-code" not in capsys.readouterr().out
    server.return_value.capture.close.assert_called_once()
    server.return_value.run.assert_not_called()


def test_port_check_sees_a_listening_socket():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert REAL_PORT_CHECK("127.0.0.1", port) is False
    assert REAL_PORT_CHECK("127.0.0.1", port) is True


@pytest.mark.parametrize(("module", "argv"), ENTRY_POINTS)
def test_max_upload_flag_reaches_server(module, argv, monkeypatch):
    unified_server = mock_server()
    monkeypatch.setattr(cli_module, "UnifiedServer", unified_server)
    monkeypatch.setattr(sys, "argv", [*argv, "--max-upload-mb", "5"])

    module.main()

    assert unified_server.call_args.kwargs["config"].collector.max_upload_bytes == 5 * 1024 * 1024


@pytest.mark.parametrize(("module", "argv"), ENTRY_POINTS)
def test_max_upload_defaults_to_one_gigabyte(module, argv, monkeypatch):
    unified_server = mock_server()
    monkeypatch.setattr(cli_module, "UnifiedServer", unified_server)
    monkeypatch.setattr(sys, "argv", argv)

    module.main()

    assert unified_server.call_args.kwargs["config"].collector.max_upload_bytes == 1024 * 1024 * 1024


def test_module_exposes_the_same_read_command_as_the_installed_cli(monkeypatch, capsys):
    for module in (cli_module, main_module):
        monkeypatch.setattr(sys, "argv", ["finchvox", "spans", "--help"])
        with pytest.raises(SystemExit) as exit_status:
            module.main()
        assert exit_status.value.code == 0
        assert "session_id" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["0", "-1", "lots"])
def test_max_upload_flag_rejects_non_positive_values(value, monkeypatch):
    monkeypatch.setattr(cli_module, "UnifiedServer", Mock())
    monkeypatch.setattr(
        sys, "argv", ["finchvox", "start", "--max-upload-mb", value]
    )

    with pytest.raises(SystemExit):
        cli_module.main()


def test_server_passes_upload_limit_to_routes(tmp_path):
    server = UnifiedServer(data_dir=tmp_path, max_upload_bytes=4096)

    with client_for(server) as client:
        response = client.get("/api/sessions")

    assert response.json()["max_upload_bytes"] == 4096


def test_every_route_accepting_a_body_has_a_size_limit(tmp_path):
    """A new upload route must choose a limit rather than accept unlimited data."""
    server = UnifiedServer(data_dir=tmp_path)
    body_routes = [
        route
        for route in server.app.routes
        if getattr(route, "methods", None) and route.methods & {"POST", "PUT", "PATCH"}
    ]

    assert body_routes
    unlimited = [
        route.path
        for route in body_routes
        if getattr(route, "max_body_size", None) is None
    ]
    assert unlimited == []


def test_upload_limit_does_not_affect_ingest_routes(tmp_path):
    server = UnifiedServer(data_dir=tmp_path, max_upload_bytes=1)

    with client_for(server) as client:
        response = client.put(f"/ingest/v1/calls/{'a' * 32}/environment", json={"note": "larger than one byte"})

    assert response.status_code == 204


def test_cli_sign_in_without_the_cli_extra_explains_how_to_install_it(monkeypatch):
    from finchvox import cli_access

    monkeypatch.setattr(cli_access, "keyring", None)
    # Scripts still read with FINCHVOX_TIMING_TOKEN; there is simply no saved sign-in.
    assert cli_access.saved_token("http://127.0.0.1:3000") is None
    for action in (lambda: cli_access.login(Mock(origin="http://127.0.0.1:3000")),
                   lambda: cli_access.logout("http://127.0.0.1:3000", None)):
        with pytest.raises(ValueError, match=r"finchvox\[cli\]"):
            action()


def test_a_server_runs_one_lifespan_and_refuses_overlap_or_reuse(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    with TestClient(server.app, base_url=server.origin) as running:
        with pytest.raises(RuntimeError, match="already running"), TestClient(server.app, base_url=server.origin):
            pass
        # The refused second lifespan left the running one intact.
        assert running.get("/health").status_code == 200
    with pytest.raises(RuntimeError, match="has stopped"), TestClient(server.app, base_url=server.origin):
        pass


def test_network_bind_without_an_origin_is_refused(tmp_path):
    with pytest.raises(ValueError, match="requires access.origin"):
        UnifiedServer(host="0.0.0.0", data_dir=tmp_path)
    assert not (tmp_path / "evidence.duckdb").exists()


def test_one_listener_serves_uploads_ui_and_health(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    assert not hasattr(server, "grpc_port")
    with TestClient(server.app, base_url=server.origin) as anonymous:
        assert anonymous.get("/health").json() == {"status": "healthy", "service": "finchvox"}
        assert anonymous.post("/ingest/otlp/v1/traces").status_code == 401
