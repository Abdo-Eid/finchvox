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
from finchvox.collector.config import BYTES_PER_MB, DEFAULT_MAX_UPLOAD_MB, GRPC_PORT
from finchvox.server import UnifiedServer
from finchvox.server_info import package_version


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(f"must be greater than 0, got {value}")
    return number


def add_max_upload_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--max-upload-mb",
        type=_positive_int,
        default=DEFAULT_MAX_UPLOAD_MB,
        help=(
            "Largest session zip the UI upload accepts, in MB; unzipped size limits "
            f"scale with it (default: {DEFAULT_MAX_UPLOAD_MB})"
        ),
    )


def get_version() -> str:
    """Get the package version."""
    return package_version()


def cmd_version(args):
    """Handle the 'version' subcommand."""
    print(f"finchvox version {get_version()}")
    print(f"Python {sys.version}")


def cmd_start(args):
    """Handle the 'start' subcommand."""
    if args.data_dir:
        data_dir = Path(args.data_dir).expanduser().resolve()
    else:
        data_dir = Path.home() / ".finchvox"

    print("=" * 50)
    print(f"Finchvox v{get_version()}")
    print(f"HTTP Server:  http://{args.host}:{args.port}")
    print(f"  - UI:       http://{args.host}:{args.port}")
    print(f"  - Collector: http://{args.host}:{args.port}/collector")
    print(f"gRPC Server:  {args.host}:{args.grpc_port}")
    print(f"Data Directory: {data_dir}")
    print(f"Max Upload: {args.max_upload_mb} MB")
    print("=" * 50)

    server = UnifiedServer(
        port=args.port,
        grpc_port=args.grpc_port,
        host=args.host,
        data_dir=data_dir,
        max_upload_bytes=args.max_upload_mb * BYTES_PER_MB,
    )
    server.run()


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
            case "mcp":
                from finchvox.analysis_mcp import run_mcp

                asyncio.run(run_mcp(client))
                return
            case "catalog":
                result = asyncio.run(client.get_catalog())
            case "query":
                result = asyncio.run(client.query(_read_query(args.file)))
            case "spans":
                result = asyncio.run(client.list_spans(args.session_id, args.limit, args.cursor))
            case "span":
                result = asyncio.run(client.get_span(args.session_id, args.span_id))
    except ModuleNotFoundError as error:
        if error.name not in ("mcp", "mcp_types"):
            raise
        sys.exit("Install Finchvox with the [mcp] extra to run finchvox mcp.")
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
    start_parser.add_argument(
        "--port", type=int, default=3000, help="HTTP server port (default: 3000)"
    )
    start_parser.add_argument(
        "--grpc-port",
        type=int,
        default=GRPC_PORT,
        help=f"gRPC server port (default: {GRPC_PORT})",
    )
    start_parser.add_argument(
        "--host", type=str, default="127.0.0.1", help="Host to bind to (default: 127.0.0.1)"
    )
    start_parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="Data directory for traces/logs/audio/exceptions (default: ~/.finchvox)",
    )
    add_max_upload_argument(start_parser)
    start_parser.set_defaults(func=cmd_start)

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
    mcp = subparsers.add_parser("mcp", help="Serve the saved-session tools over stdio (requires [mcp])")
    for command in (catalog, query, spans, span, mcp):
        command.add_argument("--url", default=DEFAULT_ANALYSIS_URL, help="Local Finchvox server origin")
        command.set_defaults(func=_run_read_command)

    # Parse arguments and dispatch to handler
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
