"""Command-line entry points for running Finchvox and reading saved evidence."""

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import duckdb

from finchvox.analysis_client import (
    DEFAULT_ANALYSIS_URL,
    AnalysisClient,
    AnalysisClientError,
)
from finchvox.collector.ingest_routes import connection_snippets
from finchvox.config import ConfigurationError, is_loopback_host, resolve_config
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.duckdb_replay import DuckDBReplay
from finchvox.recording_store import RecordingStoreMismatch
from finchvox.server import RUNNING_FILE, UnifiedServer
from finchvox.server_info import package_version, running_in_container
from finchvox.shared_accounts import SharedAccounts
from finchvox.shared_routes import AuditLog

START_OVERRIDES = (
    ("--host", "server", "host", str, "Bind address"),
    ("--port", "server", "http_port", int, "Listener port"),
    ("--data-dir", "server", "data_dir", str, "Finchvox data directory"),
    ("--max-import-mb", "server", "max_import_mb", int, "Largest session ZIP the Sessions page imports, in MiB"),
)


def _add_config_arguments(parser):
    parser.add_argument("--config", type=Path, help="Path to an optional Finchvox YAML file")
    for flag, _, field, value_type, help_text in START_OVERRIDES:
        parser.add_argument(flag, dest=field, type=value_type, help=help_text)


def _resolve(args):
    overrides = {
        (section, field): value
        for _, section, field, _, _ in START_OVERRIDES
        if (value := getattr(args, field)) is not None
    }
    try:
        return resolve_config(args.config, overrides=overrides)
    except ConfigurationError as error:
        sys.exit(f"Invalid Finchvox configuration: {error}")


def get_version() -> str:
    """Get the package version."""
    return package_version()


def cmd_version(args):
    """Handle the 'version' subcommand."""
    print(f"finchvox version {get_version()}")
    print(f"Python {sys.version}")


def _can_open_browser(origin: str) -> bool:
    """Only on this machine's own desktop: never in a container, over SSH, or in CI."""
    return (
        is_loopback_host(urlsplit(origin).hostname)
        and not running_in_container()
        and sys.stdout.isatty()
        and not os.environ.get("SSH_CONNECTION")
    )


def _open_when_ready(origin: str, url: str) -> None:
    """Open the setup page once the listener answers, without delaying startup."""

    def wait_then_open():
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{origin}/health", timeout=1):
                    webbrowser.open(url)
                    return
            except OSError:
                time.sleep(0.25)

    threading.Thread(target=wait_then_open, name="finchvox-open-setup", daemon=True).start()


def _finchvox_answers(origin: str) -> bool:
    try:
        with urllib.request.urlopen(f"{origin}/health", timeout=1) as response:
            return json.load(response).get("service") == "finchvox"
    except (OSError, ValueError):
        return False


def _port_is_free(host: str, port: int) -> bool:
    """Try the bind uvicorn will make, so a busy port is reported before the banner."""
    try:
        family, kind, protocol, _, address = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE,
        )[0]
    except OSError:
        return True  # An unusable host is uvicorn's error to report.
    with socket.socket(family, kind, protocol) as probe:
        try:
            probe.bind(address)
        except OSError:
            return False
    return True


def _stop_hint(pid: str | None) -> str:
    if pid is None:
        return "Stop it with Ctrl+C in the terminal where it runs."
    command = f"Stop-Process -Id {pid}" if os.name == "nt" else f"kill {pid}"
    return f"Stop it with Ctrl+C in the terminal where it runs, or run: {command}"


def _data_dir_in_use(error: Exception) -> str | None | bool:
    """The process holding the data folder's database: its PID, None if unknown, or False if not a lock error."""
    message = str(error)
    if not (isinstance(error, duckdb.IOException)
            and ("another process" in message or "Conflicting lock" in message)):
        return False
    match = re.search(r"\(PID (\d+)\)", message)
    return match[1] if match else None


def _running_instance(folder: Path) -> dict:
    try:
        details = json.loads((folder / RUNNING_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return details if isinstance(details, dict) else {}


_OFFLINE_ADVICE = {
    "start": "To run a second Finchvox at the same time, give it its own --data-dir and --port.",
    "accounts": "Account commands change the database directly, so they need Finchvox stopped.",
    "sessions": (
        "Session commands read the database directly, so they need Finchvox stopped. "
        "While it runs, download a call from its replay page instead."
    ),
}


def _exit_data_dir_in_use(folder: Path, pid: str | None, origin: str, *, command: str) -> None:
    running = _running_instance(folder)
    pid = pid or (str(running["pid"]) if isinstance(running.get("pid"), int) else None)
    lines = ["Finchvox is already running with this data folder.", f"  Folder:  {folder}"]
    if pid is not None:
        lines.append(f"  Process: {pid}")
    address = next((url for url in (running.get("origin"), origin) if isinstance(url, str) and _finchvox_answers(url)),
                   None)
    if address:
        lines.append(f"  Open:    {address}")
    lines += ["", _stop_hint(pid), _OFFLINE_ADVICE[command]]
    sys.exit("\n".join(lines))


def _exit_port_in_use(origin: str, port: int) -> None:
    if _finchvox_answers(origin):
        lines = [
            f"Another Finchvox is already running at {origin}, with a different data folder.", "",
            "Stop it first (Ctrl+C in the terminal where it runs), or start this one on another port:",
            f"  finchvox start --port {port + 1}",
        ]
    else:
        lines = [
            f"Port {port} is already in use by another program.", "",
            "Stop that program, or start Finchvox on a free port:",
            f"  finchvox start --port {port + 1}",
            "Agents send calls to an address that includes the port, so update their upload address too.",
        ]
    sys.exit("\n".join(lines))


def cmd_start(args):
    """Handle the 'start' subcommand."""
    config, _ = _resolve(args)
    settings = config.server
    origin = config.public_origin(settings.host, settings.http_port)
    try:
        if config.access.tls_certificate:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(config.access.tls_certificate, config.access.tls_private_key)
        server = UnifiedServer(config=config)
    except duckdb.IOException as error:
        if (pid := _data_dir_in_use(error)) is False:
            sys.exit(str(error))
        _exit_data_dir_in_use(settings.data_dir, pid, origin, command="start")
    except (OSError, RecordingStoreMismatch, ValueError) as error:
        sys.exit(str(error))
    # Checked before the banner, so a server that can't listen never prints a setup code.
    if not _port_is_free(settings.host, settings.http_port):
        server.capture.close()
        _exit_port_in_use(origin, settings.http_port)

    print("=" * 50)
    print(f"Finchvox v{get_version()}")
    print(f"Open:          {server.origin}")
    if server.first_admin_created:
        print(f"First admin:   {config.access.first_admin}, created from access.first_admin")
    elif code := server.accounts.setup_code():
        setup_url = f"{server.origin}/auth/setup?{urlencode({'code': code})}"
        print(f"First-admin setup code (valid for one hour): {code}")
        print(f"Create the first admin: {setup_url}")
        if _can_open_browser(server.origin):
            _open_when_ready(server.origin, setup_url)
    print(f"Uploads:       {server.origin}/ingest (add a deployment in Settings -> Team)")
    print(f"Data Directory: {settings.data_dir}")
    print(f"Recordings:   {config.recording_store.backend}")
    print(f"Max Import: {config.server.max_import_mb} MiB")
    # Without a terminal, stdout is block-buffered: flush so the setup code shows
    # in a log or process manager while the server runs, not after it stops.
    print("=" * 50, flush=True)
    server.run()


def cmd_config(args):
    config, sources = _resolve(args)
    if args.config_command == "validate":
        print("Configuration is valid.")
        return
    settings = config.model_dump(mode="json")
    s3 = settings["recording_store"]["s3"]
    for key in ("endpoint", "bucket", "prefix"):
        if s3[key] is not None:
            s3[key] = "<redacted>"
    if settings["access"]["first_admin_password"] is not None:
        settings["access"]["first_admin_password"] = "<redacted>"
    print(json.dumps({"config": settings, "sources": sources}, indent=2))


def _read_query(path: str) -> dict:
    if path == "-":
        request = json.load(sys.stdin)
    else:
        with Path(path).open(encoding="utf-8") as handle:
            request = json.load(handle)
    if not isinstance(request, dict):
        raise TypeError("The query must be a JSON object.")
    return request


def _run_read_command(args: argparse.Namespace) -> None:
    from finchvox.cli_access import saved_token

    try:
        origin = AnalysisClient(args.url).origin
        token = os.environ.get("FINCHVOX_API_KEY") or saved_token(origin)
        client = AnalysisClient(origin, token=token, ca_file=args.ca_file)
        match args.command:
            case "catalog":
                result = asyncio.run(client.get_catalog(args.dataset))
            case "query":
                result = asyncio.run(client.query(_read_query(args.file)))
            case "spans":
                result = asyncio.run(client.list_spans(args.session_id, args.limit, args.cursor))
            case "span":
                result = asyncio.run(client.get_span(args.session_id, args.span_id))
    except AnalysisClientError as error:
        print(json.dumps(error.to_dict()), file=sys.stderr)
        sys.exit(1)
    except (OSError, TypeError, ValueError) as error:
        sys.exit(str(error))
    print(json.dumps(result, indent=2))


def cmd_access(args):
    from finchvox.cli_access import login, logout

    try:
        client = AnalysisClient(args.url, ca_file=args.ca_file)
        if args.command == "login":
            login(client)
            print(f"Timing access saved for {client.origin}.")
        else:
            logout(client.origin, args.ca_file)
            print(f"Signed out of CLI access for {client.origin}.")
    except (AnalysisClientError, OSError, ValueError) as error:
        sys.exit(str(error))


def cmd_accounts(args):
    config, _ = _resolve(args)
    origin = config.public_origin(config.server.host, config.server.http_port)
    try:
        capture = DuckDBCapture(
            config.server.data_dir, recording_settings=config.recording_store, existing_only=True,
        )
        try:
            accounts = SharedAccounts(capture)
            match args.accounts_command:
                case "recover-admin":
                    code = accounts.link("reset", args.name, operator_only=True)
                    print(f"{origin}/auth/reset?code={code}")
                case "issue-uploader":
                    print(connection_snippets(origin, accounts.deployment(args.name)))
                case "revoke-uploader":
                    accounts.deployment(args.name, revoke=True)
                case "reset-restored-access":
                    accounts.reset_restored_access()
        finally:
            capture.close()
    except duckdb.IOException as error:
        if (pid := _data_dir_in_use(error)) is False:
            sys.exit(f"Account maintenance failed: {error}")
        _exit_data_dir_in_use(config.server.data_dir, pid, origin, command="accounts")
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Account maintenance failed: {error}")


def _format_start(seconds: float | None) -> str:
    if not seconds:
        return "-"
    return datetime.fromtimestamp(seconds).astimezone().strftime("%Y-%m-%d %H:%M")


def _list_sessions(replay: DuckDBReplay) -> None:
    sessions = replay.list_all()
    if not sessions:
        print("No saved calls.")
        return
    for session in sessions:
        duration = session.get("duration_ms")
        print("  ".join((
            session["session_id"],
            _format_start(session.get("start_time")),
            f"{duration / 1000:.0f}s" if duration is not None else "-",
            session.get("service_name") or "-",
        )))


def _export_sessions(replay: DuckDBReplay, session_ids: list[str], output: Path, audit: AuditLog) -> list[str]:
    """Write each call's ZIP, the same archive the replay page's Download button makes."""
    output.mkdir(parents=True, exist_ok=True)
    missing = []
    for session_id in session_ids:
        session = replay.open(session_id, load_metadata=False)
        if session is None:
            missing.append(session_id)
            continue
        target = output / f"finchvox_session_{session.session_id}.zip"
        partial = target.with_suffix(".zip.partial")
        with session.to_zip() as archive, partial.open("wb") as handle:
            shutil.copyfileobj(archive, handle)
        partial.replace(target)
        # Logged like a browser download; the identity says no account was involved.
        audit.record("offline-cli", "zip_download", session.session_id, 200)
        print(target)
    return missing


def cmd_sessions(args):
    config, _ = _resolve(args)
    origin = config.public_origin(config.server.host, config.server.http_port)
    data_dir = config.server.data_dir
    if args.sessions_command == "export" and not (args.session_ids or args.all):
        sys.exit("Name the calls to export, or use --all. List them with: finchvox sessions list")
    try:
        capture = DuckDBCapture(data_dir, recording_settings=config.recording_store, existing_only=True)
        try:
            replay = DuckDBReplay(capture)
            if args.sessions_command == "list":
                _list_sessions(replay)
                return
            session_ids = args.session_ids or [session["session_id"] for session in replay.list_all()]
            audit = AuditLog(data_dir / "audit", config.access.audit_max_mb * 1024**2)
            missing = _export_sessions(replay, session_ids, args.output, audit)
        finally:
            capture.close()
    except duckdb.IOException as error:
        if (pid := _data_dir_in_use(error)) is False:
            sys.exit(f"Session export failed: {error}")
        _exit_data_dir_in_use(data_dir, pid, origin, command="sessions")
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Session export failed: {error}")
    if missing:
        sys.exit(f"Not found: {', '.join(missing)}. List saved calls with: finchvox sessions list")


def main(argv: list[str] | None = None):
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="finchvox",
        description="Finchvox - local Voice AI session replay for LiveKit Agents and Pipecat",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(
        title="commands",
        description="Available commands",
        dest="command",
        required=True,
    )

    # 'start' subcommand
    start_parser = subparsers.add_parser(
        "start",
        help="Start the unified server",
        description="Start Finchvox: uploads, replay UI and timing API on one listener",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  finchvox start                           # Start with defaults
  finchvox start --port 8000               # Custom port
  finchvox start --data-dir ./my-data      # Custom data directory
  finchvox start --max-import-mb 4096      # Allow session ZIP imports up to 4 GB
        """,
    )
    _add_config_arguments(start_parser)
    start_parser.set_defaults(func=cmd_start)

    config_parser = subparsers.add_parser("config", help="Inspect or validate startup configuration offline")
    config_commands = config_parser.add_subparsers(dest="config_command", required=True)
    for name, description in (
        ("show", "Show resolved settings and their sources, with S3 targets redacted"),
        ("validate", "Validate settings without opening the data directory or recording store"),
    ):
        command = config_commands.add_parser(name, help=description)
        _add_config_arguments(command)
        command.set_defaults(func=cmd_config)

    # 'version' subcommand
    version_parser = subparsers.add_parser(
        "version",
        help="Display version information",
        description="Display FinchVox version and Python version",
    )
    version_parser.set_defaults(func=cmd_version)

    catalog = subparsers.add_parser("catalog", help="Discover datasets, fields and example queries")
    catalog.add_argument("--dataset", help="Show only one dataset and its example queries")
    query = subparsers.add_parser("query", help="Ask a question across calls from a JSON file: rows, or metrics by group")
    query.add_argument("file", nargs="?", default="-", help="Query JSON file (default: stdin)")
    spans = subparsers.add_parser("spans", help="List a page of timing-only spans in a session")
    spans.add_argument("session_id")
    spans.add_argument("--limit", type=int, default=50)
    spans.add_argument("--cursor", help="Cursor returned by the preceding page")
    span = subparsers.add_parser("span", help="Read timing evidence and a replay link for one span")
    span.add_argument("session_id")
    span.add_argument("span_id")
    for command in (catalog, query, spans, span):
        command.add_argument("--url", default=DEFAULT_ANALYSIS_URL, help="Finchvox origin")
        command.add_argument("--ca-file", help="Trusted CA certificate for an internal HTTPS origin")
        command.set_defaults(func=_run_read_command)

    for name in ("login", "logout"):
        command = subparsers.add_parser(name, help=f"{name.title()} for timing access")
        command.add_argument("--url", required=True, help="Finchvox origin (HTTPS, or loopback HTTP)")
        command.add_argument("--ca-file", help="Trusted CA certificate for an internal HTTPS origin")
        command.set_defaults(func=cmd_access)

    accounts = subparsers.add_parser("accounts", help="Offline account maintenance; stop Finchvox first")
    accounts_commands = accounts.add_subparsers(dest="accounts_command", required=True)
    for name in ("recover-admin", "issue-uploader", "revoke-uploader", "reset-restored-access"):
        command = accounts_commands.add_parser(name)
        _add_config_arguments(command)
        if name != "reset-restored-access":
            command.add_argument("name")
        command.set_defaults(func=cmd_accounts)

    sessions = subparsers.add_parser(
        "sessions", help="List or export saved calls offline; stop Finchvox first",
        description="Read saved calls straight from the data directory while Finchvox is stopped.",
    )
    sessions_commands = sessions.add_subparsers(dest="sessions_command", required=True)
    session_list = sessions_commands.add_parser("list", help="List saved calls, newest first")
    session_export = sessions_commands.add_parser(
        "export", help="Write calls as ZIPs that Import session accepts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  finchvox sessions export <session-id> --output ./calls
  finchvox sessions export --all --output ./calls --data-dir ./.finchvox-data
        """,
    )
    session_export.add_argument("session_ids", nargs="*", metavar="session-id")
    session_export.add_argument("--all", action="store_true", help="Export every saved call")
    session_export.add_argument("--output", type=Path, default=Path("."), help="Folder for the ZIPs (default: here)")
    for command in (session_list, session_export):
        _add_config_arguments(command)
        command.set_defaults(func=cmd_sessions)

    # Parse arguments and dispatch to handler
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
