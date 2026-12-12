"""Command-line entry points for running Finchvox and reading saved evidence."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from finchvox.analysis_client import (
    DEFAULT_ANALYSIS_URL,
    AnalysisClient,
    AnalysisClientError,
)
from finchvox.config import ConfigurationError, resolve_config
from finchvox.recording_store import RecordingStoreMismatch
from finchvox.server import UnifiedServer
from finchvox.server_info import package_version

START_OVERRIDES = (
    ("--host", "server", "host", str, "HTTP and gRPC bind address"),
    ("--port", "server", "http_port", int, "HTTP listener port"),
    ("--grpc-port", "server", "grpc_port", int, "gRPC listener port"),
    ("--data-dir", "server", "data_dir", str, "Finchvox data directory"),
    ("--max-upload-mb", "collector", "max_upload_mb", int, "Maximum UI ZIP request size in MiB"),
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


def cmd_start(args):
    """Handle the 'start' subcommand."""
    config, _ = _resolve(args)
    try:
        server = UnifiedServer(config=config)
    except (RecordingStoreMismatch, ValueError) as error:
        sys.exit(str(error))
    settings = config.server
    http_host = f"[{settings.host}]" if ":" in settings.host and not settings.host.startswith("[") else settings.host
    http = f"http://{http_host}:{settings.http_port}"

    print("=" * 50)
    print(f"Finchvox v{get_version()}")
    print(f"HTTP Server:  {http}")
    print(f"  - UI:       {http}")
    print(f"  - Collector: {http}/collector")
    print(f"gRPC Server:  {http_host}:{settings.grpc_port}")
    print(f"Data Directory: {settings.data_dir}")
    print(f"Recordings:   {config.recording_store.backend}")
    print(f"Max Upload: {config.collector.max_upload_mb} MiB")
    print("=" * 50)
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
    try:
        client = AnalysisClient(args.url)
        match args.command:
            case "catalog":
                result = asyncio.run(client.get_catalog())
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
        description="Start the FinchVox unified server (gRPC + HTTP)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  finchvox start                           # Start with defaults
  finchvox start --port 8000               # Custom HTTP port
  finchvox start --grpc-port 4318          # Custom gRPC port
  finchvox start --data-dir ./my-data      # Custom data directory
  finchvox start --max-upload-mb 4096      # Allow session uploads up to 4 GB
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
    query = subparsers.add_parser("query", help="Read rows or counts using a JSON query")
    query.add_argument("file", nargs="?", default="-", help="Query JSON file (default: stdin)")
    spans = subparsers.add_parser("spans", help="List a page of timing-only spans in a session")
    spans.add_argument("session_id")
    spans.add_argument("--limit", type=int, default=50)
    spans.add_argument("--cursor", help="Cursor returned by the preceding page")
    span = subparsers.add_parser("span", help="Read timing evidence and a replay link for one span")
    span.add_argument("session_id")
    span.add_argument("span_id")
    for command in (catalog, query, spans, span):
        command.add_argument("--url", default=DEFAULT_ANALYSIS_URL, help="Local Finchvox server origin")
        command.set_defaults(func=_run_read_command)

    # Parse arguments and dispatch to handler
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
