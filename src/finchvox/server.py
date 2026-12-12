"""
Unified FinchVox server combining collector and UI functionality.

This module provides a single server that handles both data collection
(audio, logs, exceptions, OTLP traces) and the web UI for viewing traces.
"""

import asyncio
import os
import signal
from concurrent import futures
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from threading import Timer

import duckdb
import grpc
import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from loguru import logger
from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import (
    add_LogsServiceServicer_to_server,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import (
    add_TraceServiceServicer_to_server,
)
from starlette.concurrency import run_in_threadpool

from finchvox.analysis_query import SQLAnalysisReader
from finchvox.analysis_routes import register_analysis_routes
from finchvox.audio_compressor import compress_pending_sessions
from finchvox.collector.audio_handler import AudioHandler, stage_final_recording
from finchvox.collector.collector_routes import (
    register_audio_chunk_routes,
    register_livekit_artifact_routes,
)
from finchvox.collector.livekit_recording import LiveKitRecordingReceiver
from finchvox.collector.observability_routes import register_observability_routes
from finchvox.collector.otlp_http import OtlpHttpReceiver
from finchvox.collector.service import LogCollectorServicer, TraceCollectorServicer
from finchvox.config import FinchvoxConfig
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.duckdb_replay import DuckDBReplay
from finchvox.recording_store import RecordingStore
from finchvox.server_info import ServerInfo
from finchvox.ui_routes import register_ui_routes

_DELETE_CLEANUP_WAIT_SECONDS = 0.25


class _ManagedHTTPServer(uvicorn.Server):
    def capture_signals(self):
        # UnifiedServer.run owns signals for both listeners and the shutdown deadline.
        return nullcontext()


class UnifiedServer:
    """
    Unified server managing both gRPC (OTLP traces) and HTTP (collector + UI).

    This server provides:
    - gRPC endpoint for OpenTelemetry trace collection (default port 4317)
    - HTTP endpoints for audio/logs/exceptions collection (under /collector prefix)
    - Web UI and REST API for viewing traces (at root /)
    """

    def __init__(
        self,
        port: int | None = None,
        grpc_port: int | None = None,
        host: str | None = None,
        data_dir: Path | None = None,
        max_upload_bytes: int | None = None,
        store: RecordingStore | None = None,
        *,
        config: FinchvoxConfig | None = None,
    ):
        """
        Initialize the unified server. The CLI passes only the validated config.

        Embedded callers can also pass the low-level overrides below (including
        a port of zero or a byte limit below one MiB). They take precedence for
        the running server; ``self.config`` remains the supplied startup settings.

        Args:
            port: HTTP server port (default: 3000)
            grpc_port: gRPC server port (default: 4317)
            host: Host to bind to (default: "127.0.0.1")
            data_dir: Base data directory (default: ~/.finchvox)
            max_upload_bytes: Largest session zip the UI upload accepts
            store: Recording bytes target; defaults to the data directory
        """
        self.config = config if config is not None else FinchvoxConfig()
        settings = self.config.server
        # Direct construction also supports embedded servers and test listeners
        # on port 0, and byte-sized request limits smaller than one MiB.
        self.port = settings.http_port if port is None else port
        self.grpc_port = settings.grpc_port if grpc_port is None else grpc_port
        self.host = settings.host if host is None else host
        self.data_dir = settings.data_dir if data_dir is None else data_dir
        self.max_upload_bytes = self.config.collector.max_upload_bytes if max_upload_bytes is None else max_upload_bytes

        self.capture = DuckDBCapture(self.data_dir, store, recording_settings=self.config.recording_store)
        self.sessions = DuckDBReplay(self.capture)
        self.audio_handler = AudioHandler(self.capture.chunk_dir, is_deleted=self.capture.trace_deleted)
        self.recordings = LiveKitRecordingReceiver(
            self.data_dir, resolve_trace=self.capture.resolve_recording,
            publish_upload=self.capture.publish_recording, deleted_job=self.capture.deleted_job,
            maintenance=self.config.maintenance,
        )
        self._storage_ready = False
        self._cleanup_wake: asyncio.Event | None = None
        self._cleanup_pass: asyncio.Event | None = None

        # Server instances
        self.grpc_server = None
        self.http_server = None
        self.shutdown_event = asyncio.Event()
        self._is_shutting_down = False
        self._owns_signals = False

        # Create unified FastAPI app
        self.app = self._create_app()

    def _export_traces(self, request):
        response = self.capture.export_traces(request)
        self.recordings.notify_trace_written()
        return response

    async def _prepare_storage(self) -> None:
        if not self._storage_ready:
            await run_in_threadpool(self.capture.recover_artifacts)
            self._storage_ready = True

    @asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        try:
            await self._prepare_storage()
            async with self.recordings.lifespan(app):
                stop_cleanup = asyncio.Event()
                self._cleanup_wake = asyncio.Event()
                self._cleanup_pass = asyncio.Event()
                cleanup = asyncio.create_task(self._retry_recording_cleanup(stop_cleanup))
                try:
                    yield
                finally:
                    stop_cleanup.set()
                    self._cleanup_wake.set()
                    await cleanup
                    self._cleanup_wake = self._cleanup_pass = None
        finally:
            if self.grpc_server is not None:
                await run_in_threadpool(self.grpc_server.stop(self.config.server.shutdown_grace_seconds).wait)
            self.capture.close()

    async def _retry_recording_cleanup(self, stop: asyncio.Event):
        wake = self._cleanup_wake
        while True:
            try:
                await asyncio.wait_for(wake.wait(), timeout=self.config.maintenance.recording_reconcile_interval_seconds)
            except TimeoutError:
                pass
            if stop.is_set():
                return
            wake.clear()
            try:
                await run_in_threadpool(self.capture.reconcile_recordings)
            except (OSError, duckdb.IOException):
                logger.exception("Could not retry recording cleanup")
            finally:
                self._cleanup_pass.set()
                self._cleanup_pass = asyncio.Event()

    async def _delete_session(self, session_id: str) -> bool:
        if self._cleanup_wake is None:
            return await run_in_threadpool(self.capture.delete, session_id)
        call_id = await run_in_threadpool(self.capture.hide_session, session_id)
        if await run_in_threadpool(self.capture.deletion_complete, call_id):
            return True
        cleanup_pass = self._cleanup_pass
        self._cleanup_wake.set()
        try:
            await asyncio.wait_for(cleanup_pass.wait(), timeout=_DELETE_CLEANUP_WAIT_SECONDS)
        except TimeoutError:
            return False
        return await run_in_threadpool(self.capture.deletion_complete, call_id)

    def _create_app(self) -> FastAPI:
        """
        Create unified FastAPI application with both collector and UI routes.

        Returns:
            Configured FastAPI application
        """
        app = FastAPI(
            title="FinchVox Unified Server",
            description="Combined collector and UI server for voice AI observability",
            version="0.1.0",
            lifespan=self._lifespan,
        )

        # Register UI routes first (includes static file mounts)
        server_info = ServerInfo.describe(
            data_dir=self.data_dir,
            max_upload_bytes=self.max_upload_bytes,
            host=self.host,
            http_port=self.port,
            grpc_port=self.grpc_port,
        )
        register_ui_routes(
            app, self.data_dir, self.max_upload_bytes, server_info, recordings=self.recordings,
            repository=self.sessions, delete_session=self._delete_session,
        )
        capture = self.capture

        async def write_report(report, trace_id):
            return await run_in_threadpool(capture.store_report, report, trace_id)

        async def write_recording(trace_id, upload, extension, max_bytes):
            async with stage_final_recording(capture.staging_dir, upload, extension, max_bytes) as (audio, size):
                await run_in_threadpool(capture.store_recording, trace_id, audio)
                return size

        register_analysis_routes(app, SQLAnalysisReader(capture))
        register_livekit_artifact_routes(app, "/collector", write_report, write_recording, capture.store_environment)
        register_audio_chunk_routes(app, self.audio_handler)

        # LiveKit's own uploads, for agents pointed here with LIVEKIT_OBSERVABILITY_URL
        register_observability_routes(
            app,
            OtlpHttpReceiver(self._export_traces, capture.export_logs),
            self.recordings,
        )

        return app

    async def start_grpc(self):
        """Start the gRPC server for OTLP trace collection."""
        await self._prepare_storage()
        if self._is_shutting_down:
            return
        # Create gRPC server with thread pool
        self.grpc_server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=self.config.collector.max_workers)
        )

        # Register trace service
        trace_servicer = TraceCollectorServicer(self._export_traces)
        add_TraceServiceServicer_to_server(trace_servicer, self.grpc_server)

        # Register logs service
        log_servicer = LogCollectorServicer(self.capture.export_logs)
        add_LogsServiceServicer_to_server(log_servicer, self.grpc_server)

        # Bind gRPC to the same interface as the HTTP UI. Keeping the default
        # on loopback matters because traces, transcripts, tool payloads, and
        # audio can contain sensitive data. Use --host 0.0.0.0 explicitly when
        # Finchvox must be reachable from another container or machine.
        grpc_host = self.host
        if ":" in grpc_host and not grpc_host.startswith("["):
            grpc_host = f"[{grpc_host}]"
        bind_address = f"{grpc_host}:{self.grpc_port}"
        bound_port = self.grpc_server.add_insecure_port(bind_address)
        if bound_port == 0:
            raise RuntimeError(f"Failed to bind OTLP gRPC server to {bind_address}")
        self.grpc_port = bound_port

        # Start serving
        self.grpc_server.start()

    async def start_http(self):
        """Start the HTTP server using uvicorn."""
        # Configure uvicorn server
        config = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.port,
            log_level="info",
            access_log=True,
            timeout_graceful_shutdown=self.config.server.shutdown_grace_seconds,
        )
        server_type = _ManagedHTTPServer if self._owns_signals else uvicorn.Server
        self.http_server = server_type(config)

        # Run server until shutdown event
        await self.http_server.serve()

    async def start(self):
        """Start both gRPC and HTTP servers concurrently."""
        await self.start_grpc()
        if self._is_shutting_down:
            self.capture.close()
            return

        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            compress_pending_sessions,
            args=(self.capture.chunk_dir,),
            trigger="interval",
            seconds=self.config.maintenance.compression_interval_seconds,
            next_run_time=datetime.now(scheduler.timezone),
        )
        scheduler.start()
        try:
            await self.start_http()
        finally:
            scheduler.shutdown(wait=False)

    async def stop(self, grace_period: int | None = None):
        """
        Gracefully stop both servers.

        Args:
            grace_period: Seconds to wait for in-flight requests to complete
        """
        # Prevent multiple shutdown attempts
        if self._is_shutting_down:
            return

        self._is_shutting_down = True
        if grace_period is None:
            grace_period = self.config.server.shutdown_grace_seconds
        logger.info(f"Shutting down servers (grace period: {grace_period}s)")

        # Stop HTTP server
        if self.http_server:
            logger.info("Stopping HTTP server...")
            self.http_server.should_exit = True
            await asyncio.sleep(0.1)  # Give it time to process shutdown

        # Stop gRPC server
        if self.grpc_server:
            logger.info("Stopping gRPC server...")
            self.grpc_server.stop(grace_period)

        logger.info("Shutdown requested for both listeners")

    def run(self):
        """
        Blocking entry point for running the unified server.

        Owns command-line signals and the process shutdown deadline. Embedded
        callers using the ASGI lifespan or ``start`` own their process lifetime.
        """

        deadline = None

        async def run_with_signals():
            loop = asyncio.get_running_loop()
            def handle_shutdown(signum):
                nonlocal deadline
                if deadline is not None:
                    return
                grace = self.config.server.shutdown_grace_seconds
                # Cancelling an await cannot stop synchronous storage I/O. Let
                # normal shutdown join its workers or end this CLI process.
                # Unfinished work remains in DuckDB or the pending upload queue.
                deadline = Timer(grace, os._exit, args=(1,))
                deadline.daemon = True
                deadline.start()
                logger.info(f"Received signal {signum}; process exits if shutdown exceeds {grace}s")
                asyncio.create_task(self.stop())

            def schedule_shutdown(signum, _frame):
                loop.call_soon_threadsafe(handle_shutdown, signum)

            previous = {}
            self._owns_signals = True
            try:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous[sig] = signal.signal(sig, schedule_shutdown)
                await self.start()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
                self._owns_signals = False

        try:
            asyncio.run(run_with_signals())
        finally:
            # Keep the watchdog armed while asyncio shuts down its tasks.
            if deadline is not None:
                deadline.cancel()
