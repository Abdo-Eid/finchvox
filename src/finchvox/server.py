"""
The Finchvox server: one HTTP(S) listener for evidence uploads under
``/ingest``, the replay UI, and the analysis API.
"""

import asyncio
import json
import logging
import os
import signal
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from threading import Timer

import duckdb
import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from loguru import logger
from starlette.concurrency import run_in_threadpool

from finchvox.analysis_query import SQLAnalysisReader
from finchvox.analysis_routes import register_analysis_routes
from finchvox.audio_compressor import compress_pending_sessions
from finchvox.collector.audio_handler import AudioHandler
from finchvox.collector.ingest_routes import register_ingest_routes
from finchvox.collector.livekit_recording import LiveKitRecordingReceiver
from finchvox.collector.otlp_http import OtlpHttpReceiver
from finchvox.config import FinchvoxConfig, is_loopback_host
from finchvox.duckdb_capture import DuckDBCapture
from finchvox.duckdb_replay import DuckDBReplay
from finchvox.log_file import forward_uvicorn, open_log_file
from finchvox.log_file import prune as prune_log_file
from finchvox.mcp_server import create_mcp
from finchvox.query_capacity import QueryCapacity
from finchvox.recording_store import RecordingStore
from finchvox.server_info import ServerInfo, package_version
from finchvox.shared_accounts import AccountError, SharedAccounts
from finchvox.shared_routes import (
    AuditLog,
    RedactAccessLog,
    SharedAccess,
    register_shared_routes,
)
from finchvox.ui_routes import register_ui_routes

# The running server's process ID and address, written in its data folder while
# it runs. `finchvox start` reads it only after finding that folder's database
# locked, so a file left by a crash is never trusted on its own.
RUNNING_FILE = "running.json"

_DELETE_CLEANUP_WAIT_SECONDS = 0.25


class _ManagedHTTPServer(uvicorn.Server):
    def capture_signals(self):
        # UnifiedServer.run owns signals for both listeners and the shutdown deadline.
        return nullcontext()


class UnifiedServer:
    """
    The single Finchvox listener.

    - ``/ingest``: authenticated evidence uploads (see ``ingest_routes``)
    - ``/``: the replay UI and its API, behind browser sign-in
    - ``/api/v1``: the timing analysis API, behind a timing credential
    """

    def __init__(
        self,
        port: int | None = None,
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
        self.host = settings.host if host is None else host
        self.data_dir = settings.data_dir if data_dir is None else data_dir
        self.max_upload_bytes = self.config.server.max_import_bytes if max_upload_bytes is None else max_upload_bytes
        if not is_loopback_host(self.host) and self.config.access.origin is None:
            # The same rule FinchvoxConfig applies, for a host passed directly here:
            # a network bind needs a stated origin, so plain HTTP stays on loopback.
            raise ValueError(f"Binding to {self.host} requires access.origin")

        self.capture = DuckDBCapture(self.data_dir, store, recording_settings=self.config.recording_store)
        access = self.config.access
        self.origins = self.config.public_origins(self.host, self.port)
        self.origin = self.origins[0]
        try:
            self.accounts = SharedAccounts(self.capture)
            self.first_admin_created = self._create_configured_admin()
            self.audit = AuditLog(self.data_dir / "audit", access.audit_max_mb * 1024**2)
        except BaseException:
            self.capture.close()
            raise
        self.sessions = DuckDBReplay(self.capture)
        self.audio_handler = AudioHandler(self.capture.chunk_dir, is_deleted=self.capture.trace_deleted)
        self.recordings = LiveKitRecordingReceiver(
            self.data_dir, resolve_trace=self.capture.resolve_recording,
            publish_upload=self.capture.publish_recording, deleted_job=self.capture.deleted_job,
            maintenance=self.config.maintenance,
        )
        self._storage_ready = False
        self._lifespan_state = "new"  # new, running, stopped
        self._cleanup_wake: asyncio.Event | None = None
        self._cleanup_pass: asyncio.Event | None = None

        self.http_server = None
        self.shutdown_event = asyncio.Event()
        self._is_shutting_down = False
        self._owns_signals = False
        self._log_file = False

        # Create unified FastAPI app
        self.app = self._create_app()

    def _create_configured_admin(self) -> bool:
        """Create access.first_admin while no account exists; the settings do nothing afterwards.

        The password file is read only then, so it can be deleted after the first start.
        Problems stop startup rather than fall back to a printed setup code.
        """
        access = self.config.access
        if access.first_admin is None or not self.accounts.needs_setup():
            return False
        password = access.first_admin_password
        if access.first_admin_password_file is not None:
            try:
                password = Path(access.first_admin_password_file).read_text(encoding="utf-8").rstrip("\r\n")
            except (OSError, UnicodeDecodeError) as error:
                raise ValueError(
                    f"access.first_admin_password_file: can't read {access.first_admin_password_file} ({error})"
                ) from None
        try:
            return self.accounts.create_first_admin(access.first_admin, password)
        except AccountError as error:
            raise ValueError(f"access.first_admin: {error}") from None

    def _export_traces(self, request, deployment: str):
        response = self.capture.export_traces(request, deployment)
        self.recordings.notify_trace_written()
        return response

    async def _prepare_storage(self) -> None:
        if not self._storage_ready:
            await run_in_threadpool(self.capture.recover_artifacts)
            self._storage_ready = True

    @asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        # One server owns one database connection and one cleanup worker, and
        # closes the database when its lifespan ends.
        if self._lifespan_state == "running":
            raise RuntimeError("This Finchvox server is already running; give each ASGI server its own UnifiedServer.")
        if self._lifespan_state == "stopped":
            raise RuntimeError("This Finchvox server has stopped and closed its database; create a new UnifiedServer.")
        self._lifespan_state = "running"
        running = self.data_dir / RUNNING_FILE
        try:
            await self._prepare_storage()
            # Lets a second `finchvox start` on this data folder say where this one is.
            try:
                running.write_text(json.dumps({"pid": os.getpid(), "origin": self.origin}), encoding="utf-8")
            except OSError:
                logger.warning(f"Could not write {running}; a second start will not show this server's address")
            async with self.recordings.lifespan(app), self.mcp.session_manager.run():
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
            self._lifespan_state = "stopped"
            running.unlink(missing_ok=True)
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
        Create the FastAPI application with the /ingest upload routes and the UI routes.

        Returns:
            Configured FastAPI application
        """
        app = FastAPI(
            title="FinchVox Unified Server",
            description="Open-source observability for LiveKit voice agents: uploads, replay, analysis and MCP",
            version=package_version(),
            lifespan=self._lifespan,
            # The schema is served to signed-in browsers only (see SharedAccess).
            # Swagger UI and ReDoc load their assets from a CDN, so they stay off.
            docs_url=None,
            redoc_url=None,
            redirect_slashes=False,
        )

        # Register UI routes first (includes static file mounts)
        server_info = ServerInfo.describe(
            data_dir=self.data_dir,
            max_upload_bytes=self.max_upload_bytes,
            host=self.host,
            http_port=self.port,
        )
        register_ui_routes(
            app, self.data_dir, self.max_upload_bytes, server_info, recordings=self.recordings,
            repository=self.sessions, delete_session=self._delete_session,
        )
        capture = self.capture
        reader = SQLAnalysisReader(capture)
        self.query_capacity = QueryCapacity()
        register_analysis_routes(app, reader, self.query_capacity)
        self.mcp, mcp_route = create_mcp(reader, self.sessions, self.audit, self.origins, self.query_capacity)
        app.router.routes.insert(0, mcp_route)

        @app.get("/health")
        async def health():
            return {"status": "healthy", "service": "finchvox"}

        register_shared_routes(app, self.accounts, self.audit, self.origin)
        app.add_middleware(SharedAccess, accounts=self.accounts, audit=self.audit, origins=self.origins)
        register_ingest_routes(
            app,
            otlp=OtlpHttpReceiver(self._export_traces, capture.export_logs),
            recordings=self.recordings,
            chunks=self.audio_handler,
            store_environment=capture.store_environment,
            store_recording=capture.store_recording,
            staging_dir=capture.staging_dir,
        )
        return app

    async def start_http(self):
        """Start the HTTP server using uvicorn."""
        # Configure uvicorn server
        config = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.port,
            log_level="info",
            access_log=True,
            # The exact scheme and Host are checked, so a proxy header must not
            # be able to claim an origin the client did not use.
            proxy_headers=False,
            ssl_certfile=self.config.access.tls_certificate,
            ssl_keyfile=self.config.access.tls_private_key,
            timeout_graceful_shutdown=self.config.server.shutdown_grace_seconds,
        )
        # uvicorn.Config has just (re)configured its loggers, so add the filter after it.
        access = logging.getLogger("uvicorn.access")
        if not any(isinstance(item, RedactAccessLog) for item in access.filters):
            access.addFilter(RedactAccessLog())
        if self._log_file:
            forward_uvicorn()
        server_type = _ManagedHTTPServer if self._owns_signals else uvicorn.Server
        self.http_server = server_type(config)

        # Run server until shutdown event
        await self.http_server.serve()

    async def start(self):
        """Prepare storage, then serve HTTP until shutdown."""
        await self._prepare_storage()
        if self._is_shutting_down:
            self.capture.close()
            return

        scheduler = AsyncIOScheduler()
        scheduler.add_job(self.audit.prune, "interval", hours=1)
        if self._log_file:
            scheduler.add_job(prune_log_file, args=(self.data_dir,), trigger="interval", hours=1)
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

    async def stop(self):
        """Ask the listener to finish in-flight requests and stop."""
        # Prevent multiple shutdown attempts
        if self._is_shutting_down:
            return

        self._is_shutting_down = True
        logger.info(f"Shutting down (grace period: {self.config.server.shutdown_grace_seconds}s)")
        if self.http_server:
            self.http_server.should_exit = True
            await asyncio.sleep(0.1)  # Give it time to process shutdown

    def run(self):
        """
        Blocking entry point for running the unified server.

        Owns command-line signals and the process shutdown deadline. Embedded
        callers using the ASGI lifespan or ``start`` own their process lifetime.
        """

        deadline = None
        # Only the command-line server keeps a log file: embedded and test
        # servers, and agent processes that import finchvox, never write one.
        if self.config.server.log_file:
            open_log_file(self.data_dir)
            self._log_file = True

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
