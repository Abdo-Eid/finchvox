"""Transactional capture and replay evidence for the local DuckDB store."""

import hashlib
import json
import os
import shutil
import tempfile
import time
import wave
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock
from uuid import uuid4

import duckdb
from google.protobuf.json_format import SerializeToJsonError
from loguru import logger
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceResponse,
)

from finchvox.audio_utils import (
    combine_chunks_to_temp_file,
    find_chunks,
    find_finalized_audio,
)
from finchvox.call_catalog import (
    LOCAL_DEPLOYMENT,
    CallMatchConflict,
    TraceKey,
    deployment_storage_id,
)
from finchvox.collector.audio_handler import recording_start
from finchvox.collector.config import get_sessions_base_dir
from finchvox.collector.livekit_recording import (
    PENDING_DIRECTORY,
    pending_recording_key,
)
from finchvox.collector.livekit_reports import livekit_job_id
from finchvox.collector.otlp_records import ExportUnavailable, log_record, span_record
from finchvox.config import RecordingStoreSettings
from finchvox.duckdb_analysis import (
    DuckDBAnalysis,
    analysis_outdated,
    drop_analysis_tables,
    table_layout,
)
from finchvox.duckdb_catalog import DuckDBCallCatalog
from finchvox.duckdb_documents import DuckDBDocumentStore
from finchvox.duckdb_spans import DuckDBSpanStore, StoredSpan
from finchvox.livekit_report import timestamp_to_unix_nano
from finchvox.recording_store import (
    RecordingStore,
    RecordingStoreMismatch,
    bind_recording_store,
    recording_namespace,
)
from finchvox.session import SAFE_SESSION_ID, Session
from finchvox.session_lock import session_write_lock
from finchvox.trace_fields import timestamp_nano

DEPLOYMENT = LOCAL_DEPLOYMENT
# The version and layout of the evidence tables: the main schema. Analysis tables
# live in their own schema and are rebuilt from the evidence when they change;
# accounts live in the shared schema and carry their own version.
SCHEMA_VERSION = 3
# Older versions this build no longer upgrades, and the release that does.
_UPGRADED_BY = {2: "0.0.20"}
# The statements that move the evidence schema from each version to the next,
# applied in order inside the startup transaction. Saved calls are kept in place.
# Whenever a table here or in the catalog, span or document store changes, raise
# SCHEMA_VERSION and add the statements that take the previous version to it.
_MIGRATIONS: dict[int, tuple[str, ...]] = {}
_MAIN_TABLES = """
    CREATE TABLE raw_logs (
        trace_id VARCHAR, identity VARCHAR PRIMARY KEY, payload JSON NOT NULL, pending_job_id VARCHAR
    );
    CREATE TABLE export_receipts (
        signal VARCHAR, digest VARCHAR, rejected BIGINT,
        PRIMARY KEY (signal, digest)
    );
    CREATE TABLE recording_refs (
        trace_id VARCHAR PRIMARY KEY, artifact VARCHAR, playback_start BIGINT, size_bytes BIGINT
    );
    CREATE TABLE recording_writes (
        trace_id VARCHAR, artifact VARCHAR, uncertain BOOLEAN NOT NULL,
        PRIMARY KEY (trace_id, artifact)
    );
    CREATE TABLE recording_receipts (
        trace_id VARCHAR, digest VARCHAR, PRIMARY KEY (trace_id, digest)
    );
    CREATE TABLE deleted_traces (
        trace_id VARCHAR PRIMARY KEY, session_id VARCHAR, call_id VARCHAR, purged BOOLEAN
    );
    CREATE TABLE deleted_jobs (job_id VARCHAR PRIMARY KEY, call_id VARCHAR);
    CREATE TABLE pending_trace_jobs (trace_id VARCHAR PRIMARY KEY, job_id VARCHAR);
    CREATE TABLE recording_generation (current_id VARCHAR, next_id VARCHAR);
    CREATE TABLE finchvox_schema (version INTEGER NOT NULL, layout VARCHAR NOT NULL);
"""
_recording_locks = tuple(Lock() for _ in range(64))


DATABASE_FILE = "finchvox.duckdb"
# The name the file had up to 0.0.20.
_EARLIER_DATABASE_FILE = "evidence.duckdb"


def database_path(data_dir: Path, *, rename: bool) -> Path:
    """The database file in ``data_dir``, renamed from its 0.0.20 name when ``rename`` is set.

    The write-ahead log moves first: a stop between the two moves leaves the old
    database name, so the next start finishes the rename. A read-only caller
    opens the old file where it is.
    """
    database = data_dir / DATABASE_FILE
    earlier = data_dir / _EARLIER_DATABASE_FILE
    if not earlier.is_file():
        return database
    if database.exists():
        raise RecordingStoreMismatch(
            f"Both {database} and {earlier} exist, so it isn't clear which holds the saved calls. "
            "Nothing was changed. Move the one you don't use out of the data directory."
        )
    if not rename:
        return earlier
    for suffix in (".wal", ""):
        source = earlier.with_name(earlier.name + suffix)
        target = database.with_name(database.name + suffix)
        if source.exists():
            if target.exists():  # A POSIX rename would replace it without a word.
                raise RecordingStoreMismatch(
                    f"{target} already exists, so {source} can't take its name. "
                    "Nothing else was changed. Move the stray file out of the data directory."
                )
            source.rename(target)
    logger.info(f"Renamed {earlier.name} to {database.name} in {data_dir}")
    return database


def _create_evidence_tables(db) -> None:
    """Every evidence table, as a new database gets them."""
    DuckDBCallCatalog(db)
    DuckDBSpanStore(db)
    DuckDBDocumentStore(db)
    db.execute(_MAIN_TABLES)


def expected_evidence_layout() -> str:
    """The layout this build's code creates, to compare an existing database with."""
    with duckdb.connect() as scratch:
        _create_evidence_tables(scratch)
        return table_layout(scratch, "main")


def _refuse(reason: str):
    raise RecordingStoreMismatch(
        f"This database {reason}. Nothing was changed. Start it with the Finchvox version that last opened it, "
        "or start with a clean data directory and import ZIPs exported from that version."
    )


def _recording_lock(trace_id: str):
    return _recording_locks[hash(trace_id) % len(_recording_locks)]


class DuckDBCapture:
    def __init__(
        self, data_dir: Path, store: RecordingStore | None = None, *,
        isolated_restore=False, recording_settings: RecordingStoreSettings | None = None,
        existing_only: bool = False,
    ):
        database = database_path(data_dir, rename=not existing_only)
        if existing_only and not database.is_file():
            raise FileNotFoundError(f"Finchvox database does not exist: {data_dir / DATABASE_FILE}")
        data_dir.mkdir(parents=True, exist_ok=True)
        self.chunk_dir = data_dir / "pipecat"
        self.artifact_dir = data_dir / "recordings"
        self.staging_dir = data_dir / "recording-staging"
        self.pending_dir = data_dir / PENDING_DIRECTORY
        self.db = duckdb.connect(database)
        try:
            existing = self._check_schema()
            if existing_only and not existing:
                raise RecordingStoreMismatch(f"No Finchvox schema in {database}")
            if store is None and recording_settings is not None:
                if recording_settings.backend == "s3":
                    store = RecordingStore.s3(
                        **recording_settings.s3.model_dump(),
                        stream_min_chunk_kib=recording_settings.stream_min_chunk_kib,
                    )
                else:
                    store = RecordingStore.local(
                        self.artifact_dir, stream_min_chunk_kib=recording_settings.stream_min_chunk_kib,
                    )
            self.store = bind_recording_store(
                data_dir, store or RecordingStore.local(self.artifact_dir), existing=existing,
                isolated_restore=isolated_restore,
            )
            self.lock = Lock()
            self.write_timing: Callable[[float, float, float], None] | None = None
            # Publish the version and all tables together, including the projections.
            with self.write():
                self._initialize_schema(existing)
            if self.store.local_root is None:
                self._verify_store_generation()
        except BaseException:
            self.db.close()
            raise

    def _initialize_schema(self, existing: bool) -> None:
        if existing:
            self._migrate()
        # Drop before DuckDBAnalysis runs: CREATE TABLE IF NOT EXISTS would keep an old shape.
        rebuild = existing and analysis_outdated(self.db)
        if rebuild:
            drop_analysis_tables(self.db)
        self.catalog = DuckDBCallCatalog(self.db)
        self.spans = DuckDBSpanStore(self.db)
        self.documents = DuckDBDocumentStore(self.db)
        self.analysis = DuckDBAnalysis(self.db)
        if rebuild:
            self._rebuild_analysis()
        if existing:
            return
        self.db.execute(_MAIN_TABLES)
        self.db.execute("INSERT INTO finchvox_schema VALUES (?, ?)", [SCHEMA_VERSION, self._schema_layout()])

    def _schema_layout(self) -> str:
        return table_layout(self.db, "main")

    def _migrate(self) -> None:
        """Bring an older evidence schema up to this version, in place. Runs inside the startup write."""
        version = self._stored_version
        while version < SCHEMA_VERSION:
            for statement in _MIGRATIONS[version]:
                self.db.execute(statement)
            version += 1
        if self._schema_layout() != expected_evidence_layout():
            _refuse(f"has a layout that doesn't match Finchvox evidence version {SCHEMA_VERSION}")
        if version != self._stored_version:
            self.db.execute("UPDATE finchvox_schema SET version = ?, layout = ?", [version, self._schema_layout()])
            logger.info(f"Upgraded the evidence tables from version {self._stored_version} to {version}")

    def _rebuild_analysis(self) -> None:
        """Project every saved trace again. Runs inside the caller's write transaction."""
        started = time.perf_counter()
        traces = self.db.execute(
            "SELECT deployment_key, trace_id, session_id FROM call_traces ORDER BY session_id",
        ).fetchall()
        # About 70 ms a trace, so a large store takes minutes: say what is happening.
        logger.info(f"This version changed the analysis tables. Rebuilding them for {len(traces)} saved traces...")
        for done, (deployment_key, trace_id, session_id) in enumerate(traces, 1):
            self._refresh(TraceKey(deployment_key, trace_id), session_id)
            if done % 100 == 0 and done < len(traces):
                logger.info(f"Rebuilt {done} of {len(traces)} traces")
        self.analysis.advance()
        logger.info(
            f"Rebuilt the analysis tables for {len(traces)} saved traces in {time.perf_counter() - started:.1f} s"
        )

    def _check_schema(self) -> bool:
        tables = {name for (name,) in self.db.execute("""
            SELECT table_name FROM information_schema.tables
            WHERE table_catalog = current_database() AND table_schema = 'main'
        """).fetchall()}
        if not tables:
            return False
        if "finchvox_schema" not in tables:
            _refuse("has tables but no Finchvox version stamp")
        stamps = self.db.execute("SELECT version FROM finchvox_schema").fetchall()
        if len(stamps) != 1 or not isinstance(stamps[0][0], int):
            _refuse(f"has {len(stamps)} Finchvox version stamps instead of one")
        [(version,)] = stamps
        if version in _UPGRADED_BY:
            raise RecordingStoreMismatch(
                "This database is from an older Finchvox. Nothing was changed. Start Finchvox "
                f"{_UPGRADED_BY[version]} on it once to upgrade it, then start this version."
            )
        if version > SCHEMA_VERSION:
            _refuse(f"was written by a newer Finchvox (evidence version {version}; this one reads {SCHEMA_VERSION})")
        if any(step not in _MIGRATIONS for step in range(version, SCHEMA_VERSION)):
            _refuse(f"uses evidence version {version}, which this Finchvox cannot upgrade")
        try:
            orphaned = self.db.execute("""
                SELECT EXISTS (SELECT 1 FROM recording_refs r WHERE r.artifact IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM recording_writes w WHERE w.trace_id = r.trace_id AND w.artifact = r.artifact
                ))
            """).fetchone()[0]
        except (duckdb.CatalogException, duckdb.BinderException):
            orphaned = True
        if orphaned:
            _refuse("has an incomplete recording record")
        self._stored_version = version
        return True

    def _verify_store_generation(self) -> None:
        """Fence older offline backups before any cleanup or listener starts."""
        remote, remote_etag = self.store.generation()
        row = self.db.execute("SELECT current_id, next_id FROM recording_generation").fetchone()
        current, pending = row if row else (None, None)
        if remote != current and (pending is None or remote != pending):
            raise RecordingStoreMismatch("This database snapshot does not match the S3 recording generation")
        if pending is None:
            pending = uuid4().hex
            if row is None:
                self.db.execute("INSERT INTO recording_generation VALUES (?, ?)", [current, pending])
            else:
                self.db.execute("UPDATE recording_generation SET next_id = ?", [pending])
        if remote != pending:
            self.store.set_generation(pending, remote_etag)
        self.db.execute("UPDATE recording_generation SET current_id = ?, next_id = NULL", [pending])

    @contextmanager
    def write(self):
        waiting = time.perf_counter()
        with self.lock:
            acquired = time.perf_counter()
            self.db.begin()
            try:
                yield
                committing = time.perf_counter()
                self.db.commit()
            except BaseException:
                with suppress(duckdb.TransactionException):
                    self.db.rollback()
                raise
            finished = time.perf_counter()
        if self.write_timing is not None:
            self.write_timing(acquired - waiting, committing - acquired, finished - committing)

    @contextmanager
    def read(self):
        with self.db.cursor() as reader:
            reader.begin()
            yield reader

    def close(self) -> None:
        self.db.close()

    def recover_artifacts(self) -> None:
        """Finish deletion and clear unused recording versions before starting HTTP."""
        self.reconcile_recordings()
        for path in self.staging_dir.glob(".audio-*"):
            if path.is_file():
                path.unlink(missing_ok=True)

    def reconcile_recordings(self) -> None:
        self.purge_deleted()
        with self.read() as db:
            traces = db.execute("""
                SELECT DISTINCT w.trace_id FROM recording_writes w
                WHERE NOT EXISTS (SELECT 1 FROM recording_refs r
                    WHERE r.trace_id = w.trace_id AND r.artifact = w.artifact)
                  AND NOT EXISTS (SELECT 1 FROM deleted_traces d WHERE d.trace_id = w.trace_id)
            """).fetchall()
        for (trace_id,) in traces:
            with _recording_lock(trace_id):
                self._reconcile_trace_recordings(trace_id)

    def _reconcile_trace_recordings(self, trace_id: str) -> bool:
        """Caller owns the trace's lifecycle lock. Return whether cleanup is settled."""
        with self.read() as db:
            pending = db.execute("""
                SELECT w.artifact, w.uncertain FROM recording_writes w
                WHERE w.trace_id = ? AND NOT EXISTS (SELECT 1 FROM recording_refs r
                    WHERE r.trace_id = w.trace_id AND r.artifact = w.artifact)
            """, [trace_id]).fetchall()
        settled = True
        for name, uncertain in pending:
            try:
                self.store.delete(self._recording_key(trace_id, name))
            except OSError:
                logger.exception("Could not clean up a recording")
                settled = False
                continue
            if uncertain and self.store.local_root is None:
                # An absent object does not prove a remote PUT cannot finish later.
                settled = False
                continue
            with self.write():
                self.db.execute("DELETE FROM recording_writes WHERE trace_id = ? AND artifact = ?", [trace_id, name])
        return settled

    def _receipt(self, signal: str, digest: str) -> int | None:
        row = self.db.execute(
            "SELECT rejected FROM export_receipts WHERE signal = ? AND digest = ?", [signal, digest],
        ).fetchone()
        return row[0] if row is not None else None

    def _retired(self, trace_id: str | None, job_id: str | None = None) -> bool:
        return self.db.execute("""
            SELECT EXISTS (SELECT 1 FROM deleted_traces WHERE trace_id = ? OR session_id = ?)
                OR EXISTS (SELECT 1 FROM deleted_jobs WHERE job_id = ?)
        """, [trace_id, trace_id, job_id]).fetchone()[0]

    def trace_deleted(self, trace_id: str) -> bool:
        with self.read() as db:
            return db.execute("SELECT 1 FROM deleted_traces WHERE trace_id = ? OR session_id = ?",
                              [trace_id, trace_id]).fetchone() is not None

    def deleted_job(self, job_id: str, deployment: str = DEPLOYMENT) -> bool:
        with self.read() as db:
            return db.execute("SELECT EXISTS (SELECT 1 FROM deleted_jobs WHERE job_id = ?)",
                              [deployment_storage_id(deployment, job_id)]).fetchone()[0]

    def _refresh(self, trace: TraceKey, session_id: str) -> None:
        report = self.documents.current(trace, "report")
        spans = [span.payload for span in self.spans.read(trace)]
        self.analysis.replace(session_id, spans, report.payload if report else None)
        self._save_replay_summary(trace, session_id, spans)

    def _save_replay_summary(self, trace: TraceKey, session_id: str, spans: list[dict]) -> None:
        self.db.execute("""
            UPDATE call_traces SET replay_summary = ? WHERE deployment_key = ? AND trace_id = ?
        """, [_json(Session.summarize_spans(session_id, spans)), trace.deployment_key, trace.trace_id])

    def _write_traces(self, request, digest: str, deployment: str) -> int:
        pending: dict[str, list[StoredSpan]] = defaultdict(list)
        rejected = 0
        for resource in request.resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    if (len(span.trace_id) != 16 or not any(span.trace_id)
                            or len(span.span_id) != 8 or not any(span.span_id)):
                        rejected += 1
                        continue
                    try:
                        record = span_record(span, resource, scope)
                    except (SerializeToJsonError, TypeError, ValueError):
                        logger.exception("Could not convert OTLP span")
                        rejected += 1
                        continue
                    pending[span.trace_id.hex()].append(StoredSpan(record))

        anchored_jobs = set()
        prepared_traces = []
        for source_id, spans in pending.items():
            trace = TraceKey(deployment, deployment_storage_id(deployment, source_id))
            prepared = self.spans.prepare_append(trace, spans, source_trace_id=source_id)
            rejected += prepared.result.conflicts + prepared.result.rejected
            if prepared.accepted:
                prepared_traces.append((trace, prepared, _conversation(prepared.accepted)))

        # Run conversation anchors before related traces in the same export.
        for trace, prepared, conversation in sorted(prepared_traces, key=lambda item: not item[2]):
            trace_id, spans = trace.trace_id, prepared.accepted
            jobs = {deployment_storage_id(deployment, job) for span in spans if (job := livekit_job_id(span.payload))}
            if len(jobs) > 1:
                rejected += len(spans)
                continue
            job = next(iter(jobs)) if len(jobs) == 1 else None
            pending = self.db.execute(
                "SELECT job_id FROM pending_trace_jobs WHERE trace_id = ?", [trace_id],
            ).fetchone()
            if pending is not None and job not in (None, pending[0]):
                if conversation:
                    rejected += len(spans)
                    continue
                # Keep the accepted steps without using contradictory job evidence to move the trace.
                self.db.execute("UPDATE pending_trace_jobs SET job_id = NULL WHERE trace_id = ?", [trace_id])
                job = None
            if pending is not None and conversation:
                job = pending[0]
            if self._retired(trace_id, job):
                if job is not None and (provisional := self.catalog.provisional_call(trace)) is not None:
                    retired = self.db.execute("SELECT call_id FROM deleted_jobs WHERE job_id = ?", [job]).fetchone()
                    if retired is not None:
                        self._hide_call(provisional, deleted_call_id=retired[0])
                rejected += len(spans)
                continue
            try:
                if conversation:
                    link = self.catalog.register_conversation(trace, job_id=job)
                elif job is not None:
                    link = self.catalog.link_related_trace(trace, job_id=job)
                elif pending is not None:
                    link = self.catalog.link_related_trace(trace)
                else:
                    # Pipecat and ordinary OpenTelemetry traces are replayable
                    # without a LiveKit job. An accepted late job can classify them.
                    link = self.catalog.register_trace(trace, provisional=True)
            except CallMatchConflict:
                rejected += len(spans)
                continue
            self.spans.append_prepared(trace, prepared)
            if link is None and job is not None:
                self.db.execute("""
                    INSERT INTO pending_trace_jobs VALUES (?, ?) ON CONFLICT DO NOTHING
                """, [trace_id, job])
                # A provisional replay can already exist while it waits for the job's anchor.
                link = self.catalog.link_related_trace(trace)
            elif pending is not None and job is not None:
                self.db.execute("DELETE FROM pending_trace_jobs WHERE trace_id = ?", [trace_id])
            if link is not None:
                self._refresh(trace, link.session_id)
                self.analysis.advance()
                if conversation and job is not None:
                    anchored_jobs.add(job)
        for job in anchored_jobs:
            self._link_pending(job, deployment)
        self.db.execute("INSERT INTO export_receipts VALUES ('traces', ?, ?)", [digest, rejected])
        return rejected

    def _link_pending(self, job: str, deployment: str = DEPLOYMENT) -> None:
        trace_id = self._resolve_job(self.db, job, deployment)
        if trace_id is None:
            return
        self.db.execute(
            "UPDATE raw_logs SET trace_id = ?, pending_job_id = NULL WHERE pending_job_id = ?", [trace_id, job],
        )
        rows = self.db.execute("SELECT trace_id FROM pending_trace_jobs WHERE job_id = ?", [job]).fetchall()
        for (trace_id,) in rows:
            trace = TraceKey(deployment, trace_id)
            link = self.catalog.link_related_trace(trace, job_id=job)
            if link is not None:
                self._refresh(trace, link.session_id)
                self.db.execute("DELETE FROM pending_trace_jobs WHERE trace_id = ?", [trace_id])

    def export_traces(self, request, deployment: str = DEPLOYMENT) -> ExportTraceServiceResponse:
        digest = hashlib.sha256(request.SerializeToString(deterministic=True)).hexdigest()
        digest = deployment_storage_id(deployment, digest)
        try:
            with self.write():
                rejected = self._receipt("traces", digest)
                if rejected is None:
                    rejected = self._write_traces(request, digest, deployment)
        except duckdb.Error as error:
            logger.exception("Could not commit OTLP spans")
            raise ExportUnavailable("Could not commit OTLP spans") from error
        response = ExportTraceServiceResponse()
        if rejected:
            response.partial_success.rejected_spans = rejected
            response.partial_success.error_message = "Some spans were invalid, conflicted, or belonged to a deleted call."
        return response

    def _write_logs(self, request, digest: str, deployment: str) -> int:
        rejected = position = 0
        for resource in request.resource_logs:
            for scope in resource.scope_logs:
                for log in scope.log_records:
                    position += 1
                    trace_id = log.trace_id.hex() if len(log.trace_id) == 16 and any(log.trace_id) else None
                    if not trace_id and scope.scope.name in {"chat_history", "evaluations"}:
                        rejected += 1
                        continue
                    try:
                        record = log_record(log, resource, scope)
                    except (SerializeToJsonError, TypeError, ValueError):
                        logger.exception("Could not convert OTLP log")
                        rejected += 1
                        continue
                    job = livekit_job_id(record)
                    if job:
                        job = deployment_storage_id(deployment, job)
                    if trace_id:
                        trace_id = deployment_storage_id(deployment, trace_id)
                    if not trace_id and job:
                        trace_id = self._resolve_job(self.db, job, deployment)
                    if not (trace_id or job) or self._retired(trace_id, job):
                        rejected += 1
                        continue
                    uid = next((attr.value.string_value for attr in log.attributes
                                if attr.key == "log.record.uid" and attr.value.string_value), None)
                    source = (record.get("resource"), record.get("instrumentation_scope"))
                    identity = (f"envelope:{digest}:{position}" if uid is None else
                                 "source:" + deployment_storage_id(deployment, _digest([source, uid])))
                    payload = _json(record)
                    existing = self.db.execute("SELECT payload FROM raw_logs WHERE identity = ?", [identity]).fetchone()
                    if existing is None:
                        self.db.execute(
                            "INSERT INTO raw_logs VALUES (?, ?, ?, ?)",
                            [trace_id, identity, payload, job if trace_id is None else None],
                        )
                    elif existing[0] != payload:
                        rejected += 1
        self.db.execute("INSERT INTO export_receipts VALUES ('logs', ?, ?)", [digest, rejected])
        return rejected

    def export_logs(self, request, deployment: str = DEPLOYMENT) -> ExportLogsServiceResponse:
        digest = hashlib.sha256(request.SerializeToString(deterministic=True)).hexdigest()
        digest = deployment_storage_id(deployment, digest)
        try:
            with self.write():
                rejected = self._receipt("logs", digest)
                if rejected is None:
                    rejected = self._write_logs(request, digest, deployment)
        except duckdb.Error as error:
            logger.exception("Could not commit OTLP logs")
            raise ExportUnavailable("Could not commit OTLP logs") from error
        response = ExportLogsServiceResponse()
        if rejected:
            response.partial_success.rejected_log_records = rejected
            response.partial_success.error_message = "Some logs could not be matched to a trace or saved."
        return response

    @staticmethod
    def _resolve_job(db, job: str, deployment: str = DEPLOYMENT) -> str | None:
        row = db.execute("""
            SELECT trace_id FROM call_traces AS c
            WHERE deployment_key = ? AND job_id = ? AND conversation
              AND NOT EXISTS (
                SELECT 1 FROM ambiguous_call_jobs WHERE deployment_key = c.deployment_key AND job_id = c.job_id
              )
        """, [deployment, job]).fetchone()
        return row[0] if row is not None else None

    def resolve_recording(self, report: dict, deployment: str = DEPLOYMENT) -> str | None:
        with self.read() as db:
            return self._resolve_job(db, deployment_storage_id(deployment, report["job_id"]), deployment)

    def store_environment(self, source_trace_id: str, payload: object, deployment: str = DEPLOYMENT) -> None:
        trace_id = deployment_storage_id(deployment, source_trace_id)
        with self.write():
            if self._retired(trace_id):
                raise FileNotFoundError(trace_id)
            self.documents.append(TraceKey(deployment, trace_id), "environment", payload)

    def _publish_report(self, trace: TraceKey, report: object) -> None:
        if self.documents.append(trace, "report", report) == "accepted":
            link = self.catalog.link_related_trace(trace)
            # A report adds reply timings when the spans have none, and estimates
            # for replies LiveKit did not time. Every session field it affects
            # comes from the reply rows, so unchanged rows need no new revision.
            if link is not None:
                spans = [span.payload for span in self.spans.read(trace)]
                if self.analysis.replace(link.session_id, spans, report, only_if_reply_changed=True):
                    self.analysis.advance()

    def store_recording(self, source_trace_id: str, audio: Path, deployment: str = DEPLOYMENT) -> None:
        trace_id = deployment_storage_id(deployment, source_trace_id)
        name = self._artifact_name(audio)
        digest = f"sdk:{name}"
        with _recording_lock(trace_id):
            staged = self._stage_recording(
                trace_id, name, audio, digest, report_trace=TraceKey(deployment, trace_id),
            )
            if staged is None:
                return
            size, start = staged
            with self.write():
                if self._retired(trace_id):
                    raise FileNotFoundError(trace_id)
                self._publish_audio(trace_id, name, digest, start, size)

    def publish_recording(self, pending: Path, trace_id: str, report: dict, deployment: str = DEPLOYMENT) -> None:
        trace = TraceKey(deployment, trace_id)
        job = deployment_storage_id(deployment, report["job_id"])
        audio = next(pending.glob("audio.*"), None)
        name = self._artifact_name(audio) if audio is not None else None
        digest = "redirected:" + _digest([report, name])
        try:
            with _recording_lock(trace_id):
                try:
                    staged = self._stage_recording(trace_id, name, audio, digest) if audio is not None else None
                except FileNotFoundError:
                    if self.trace_deleted(trace_id):
                        return
                    raise
                if audio is not None and staged is None:
                    return
                with self.write():
                    if self._retired(trace_id, job):
                        return
                    if self._resolve_job(self.db, job, deployment) != trace_id:
                        raise OSError("Recording target changed before publication")
                    if staged is not None:
                        size, _ = staged
                        self._publish_audio(trace_id, name, digest, _report_start(report), size)
                    else:
                        if self._recording_received(trace_id, digest):
                            return
                        self._save_recording_receipt(trace_id, digest)
                    self._publish_report(trace, report)
        except duckdb.Error as error:
            raise OSError("Could not commit pending LiveKit recording") from error

    @staticmethod
    def _artifact_name(audio: Path) -> str:
        with audio.open("rb") as source:
            return f"{hashlib.file_digest(source, 'sha256').hexdigest()}{audio.suffix}"

    @staticmethod
    def _recording_key(trace_id: str, name: str) -> str:
        return f"{recording_namespace(trace_id)}/{name}"

    def _recording_received(self, trace_id: str, digest: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM recording_receipts WHERE trace_id = ? AND digest = ?", [trace_id, digest],
        ).fetchone() is not None

    def _save_recording_receipt(self, trace_id: str, digest: str) -> None:
        self.db.execute("INSERT INTO recording_receipts VALUES (?, ?) ON CONFLICT DO NOTHING", [trace_id, digest])

    def _stage_recording(
        self, trace_id: str, name: str, audio: Path, digest: str | None, *, report_trace: TraceKey | None = None,
    ) -> tuple[int, int | None] | None:
        """Journal the write before starting I/O, under the trace lifecycle lock."""
        start = None
        with self.write():
            if self._retired(trace_id):
                raise FileNotFoundError(trace_id)
            if digest is not None and self._recording_received(trace_id, digest):
                return None
            if report_trace is not None:
                report = self.documents.current(report_trace, "report")
                start = _report_start(report.payload if report else None)
            prior = self.db.execute(
                "SELECT uncertain FROM recording_writes WHERE trace_id = ? AND artifact = ?", [trace_id, name],
            ).fetchone()
            self.db.execute("""
                INSERT INTO recording_writes VALUES (?, ?, TRUE)
                ON CONFLICT (trace_id, artifact) DO UPDATE SET uncertain = TRUE
            """, [trace_id, name])
        self.store.put(self._recording_key(trace_id, name), audio)
        with self.write():
            if not prior or not prior[0]:
                self.db.execute(
                    "UPDATE recording_writes SET uncertain = FALSE WHERE trace_id = ? AND artifact = ?",
                    [trace_id, name],
                )
        return audio.stat().st_size, start

    def _publish_audio(self, trace_id: str, name: str, digest: str, start: int | None, size: int) -> None:
        self.db.execute("""
            INSERT INTO recording_refs VALUES (?, ?, ?, ?)
            ON CONFLICT (trace_id) DO UPDATE
            SET artifact = excluded.artifact, playback_start = excluded.playback_start, size_bytes = excluded.size_bytes
        """, [trace_id, name, start, size])
        self._save_recording_receipt(trace_id, digest)

    def import_archive(self, session: Session) -> None:
        """Publish an explicitly uploaded session ZIP."""
        if not SAFE_SESSION_ID.fullmatch(session.session_id):
            raise ValueError("Invalid archive session ID")
        payloads = session.get_spans()
        if any(not isinstance(span.get("name"), str) for span in payloads):
            raise ValueError("Archive contains a span without a name")
        trace_ids = {span["trace_id_hex"] for span in payloads if isinstance(span.get("trace_id_hex"), str)}
        if len(trace_ids) > 1:
            raise ValueError("Archive contains more than one trace ID")
        source_id = next(iter(trace_ids), session.session_id)
        if not isinstance(source_id, str) or not SAFE_SESSION_ID.fullmatch(source_id):
            raise ValueError("Invalid archive trace ID")
        with self.read() as db:
            owner = db.execute("SELECT deployment_key FROM call_traces WHERE session_id = ?", [session.session_id]).fetchone()
        deployment = owner[0] if owner else DEPLOYMENT
        trace_id = deployment_storage_id(deployment, source_id)
        trace = TraceKey(deployment, trace_id)
        spans = [StoredSpan(payload, f"{index:012}") for index, payload in enumerate(payloads)]
        jobs = {job for span in payloads if (job := livekit_job_id(span))}
        job = next(iter(jobs)) if len(jobs) == 1 and _conversation(spans) else None
        if job is not None:
            job = deployment_storage_id(deployment, job)
        audio = find_finalized_audio(session.session_dir)
        start = recording_start(session.session_dir) if audio else None
        chunks = find_chunks(session.session_dir.parent, session.session_id) if audio is None else []
        logs = session.get_logs()
        exceptions = session.get_exceptions()
        report = session.read_raw_report() if session.has_report else None
        try:
            merged = combine_chunks_to_temp_file(chunks) if chunks else None
        except (wave.Error, EOFError) as error:
            raise ValueError("Archive contains an unreadable audio chunk") from error
        audio = audio or merged
        try:
            with _recording_lock(trace_id):
                name = self._artifact_name(audio) if audio is not None else None
                try:
                    staged = self._stage_recording(trace_id, name, audio, None) if audio is not None else None
                except FileNotFoundError:
                    if self.trace_deleted(trace_id):
                        raise ValueError("Cannot import a deleted call") from None
                    raise
                size = staged[0] if staged is not None else None
                self._commit_archive(session, trace, source_id, spans, job, name, size, start, logs, exceptions, report)
        finally:
            if merged is not None:
                merged.unlink(missing_ok=True)

    def _commit_archive(self, session, trace, source_id, spans, job, name, size, start, logs, exceptions, report):
        trace_id = trace.trace_id
        with self.write():
            if self._retired(trace_id, job) or self.db.execute(
                "SELECT 1 FROM deleted_traces WHERE session_id = ?", [session.session_id],
            ).fetchone():
                raise ValueError("Cannot import a deleted call")
            known = self.db.execute(
                "SELECT deployment_key, trace_id FROM call_traces WHERE session_id = ?", [session.session_id],
            ).fetchone()
            if known is not None:
                if TraceKey(*known) != trace:
                    raise ValueError("Archive trace does not match the saved session")
                self._remove_trace_evidence(trace_id, keep_recording_receipts=True)
            if job:
                link = self.catalog.register_conversation(trace, job_id=job, session_id=session.session_id)
            else:
                link = self.catalog.register_trace(trace, session_id=session.session_id)
            result = self.spans.append(trace, spans, source_trace_id=source_id)
            if result.conflicts or result.rejected:
                raise ValueError("Archive conflicts with stored spans or has invalid span records")
            if logs:
                self._import_logs(trace_id, logs)
            if exceptions:
                self.documents.append(trace, "exceptions", exceptions)
            if session.has_report:
                self.documents.append(trace, "report", report)
            if session.has_environment:
                self.documents.append(trace, "environment", session.read_environment())
            if size is not None:
                self._publish_audio(trace_id, name, _digest(["archive", name, start]),
                                    timestamp_nano(start), size)
            self._refresh(trace, link.session_id)
            if job:
                self._link_pending(job, trace.deployment_key)
            self.analysis.advance()

    def _import_logs(self, trace_id: str, logs: list[dict]) -> None:
        rows = [
            {"identity": f"archive:{trace_id}:{position:012}", "payload": _json(record)}
            for position, record in enumerate(logs)
        ]
        self.db.execute("""
            INSERT INTO raw_logs (trace_id, identity, payload)
            SELECT ?, unnest(?::STRUCT(identity VARCHAR, payload JSON)[], recursive := true)
        """, [trace_id, rows])

    def delete(self, session_id: str) -> bool:
        """Offline deletion: hide the call and make a synchronous cleanup attempt."""
        call_id = self.hide_session(session_id)
        self.purge_deleted(call_id)
        return self.deletion_complete(call_id)

    def hide_session(self, session_id: str) -> str:
        """Commit the deletion before any potentially slow storage operation."""
        with self.write():
            call = self.db.execute(
                "SELECT call_id FROM call_traces WHERE session_id = ?", [session_id],
            ).fetchone()
            if call is None:
                pending = self.db.execute(
                    "SELECT call_id FROM deleted_traces WHERE session_id = ?", [session_id],
                ).fetchone()
                if pending is None:
                    raise FileNotFoundError(session_id)
                call = pending
            else:
                self._hide_call(call[0])
        return call[0]

    def deletion_complete(self, call_id: str) -> bool:
        with self.read() as db:
            return db.execute(
                "SELECT NOT EXISTS (SELECT 1 FROM deleted_traces WHERE call_id = ? AND NOT purged)",
                [call_id],
            ).fetchone()[0]

    def confirm_deleted_recording_writes_settled(self, session_id: str) -> bool:
        """Offline only: operator has verified the provider cannot finish any earlier PUT."""
        with self.write():
            row = self.db.execute(
                "SELECT call_id FROM deleted_traces WHERE session_id = ?", [session_id],
            ).fetchone()
            if row is None:
                raise FileNotFoundError(session_id)
            self.db.execute("""
                UPDATE recording_writes SET uncertain = FALSE
                WHERE trace_id IN (SELECT trace_id FROM deleted_traces WHERE call_id = ?)
            """, row)
        return self.delete(session_id)

    def _hide_call(self, call_id: str, *, deleted_call_id: str | None = None) -> None:
        rows = self.db.execute("""
            SELECT trace_id, session_id, job_id, conversation, deployment_key FROM call_traces WHERE call_id = ?
        """, [call_id]).fetchall()
        for trace_id, session_id, job_id, conversation, deployment in rows:
            if conversation and job_id and self._resolve_job(self.db, job_id, deployment) == trace_id:
                self.db.execute("INSERT INTO deleted_jobs VALUES (?, ?) ON CONFLICT DO NOTHING", [job_id, call_id])
                self.db.execute("DELETE FROM raw_logs WHERE pending_job_id = ?", [job_id])
            self.db.execute("INSERT INTO deleted_traces VALUES (?, ?, ?, FALSE)",
                            [trace_id, session_id, deleted_call_id or call_id])
            self.analysis.delete(session_id)
            self._remove_trace_evidence(trace_id)
        self.db.execute("DELETE FROM call_traces WHERE call_id = ?", [call_id])
        self.analysis.advance()

    def _remove_trace_evidence(self, trace_id: str, *, keep_recording_receipts: bool = False) -> None:
        if not keep_recording_receipts:
            self.db.execute("DELETE FROM recording_receipts WHERE trace_id = ?", [trace_id])
        for table in (
            "raw_spans", "raw_logs", "document_revisions", "recording_refs",
            "pending_trace_jobs",
        ):
            self.db.execute(f"DELETE FROM {table} WHERE trace_id = ?", [trace_id])

    def write_deletion_ledger(self, destination: Path) -> None:
        """Export tombstones separately from the older backup they protect."""
        with self.read() as db:
            ledger = {
                "version": 2,
                "store_id": self.store.store_id,
                "traces": db.execute("SELECT trace_id, session_id, call_id FROM deleted_traces").fetchall(),
                "jobs": db.execute("SELECT job_id, call_id FROM deleted_jobs").fetchall(),
            }
        staged = tempfile.NamedTemporaryFile(  # noqa: SIM115 - close before replacing on Windows
            mode="w", encoding="utf-8", dir=destination.parent, delete=False,
        )
        path = Path(staged.name)
        try:
            with staged:
                json.dump(ledger, staged)
                staged.flush()
                os.fsync(staged.fileno())
            path.replace(destination)
        finally:
            path.unlink(missing_ok=True)

    def apply_deletion_ledger(self, source: Path) -> None:
        """Apply the latest exported ledger to an isolated restore before serving."""
        ledger = json.loads(source.read_text(encoding="utf-8"))
        if ledger.get("version") != 2:
            raise ValueError("Unrecognized deletion ledger version")
        if ledger.get("store_id") != self.store.store_id:
            raise ValueError("Deletion ledger belongs to a different recording store")
        traces = ledger["traces"]
        jobs = ledger["jobs"]
        if any(not all(isinstance(value, str) and SAFE_SESSION_ID.fullmatch(value) for value in row)
               or len(row) != 3 for row in traces):
            raise ValueError("Invalid trace record in deletion ledger")
        if any(len(row) != 2 or not all(isinstance(value, str) and value for value in row) for row in jobs):
            raise ValueError("Invalid job record in deletion ledger")
        with self.write():
            affected = set()
            for trace_id, session_id, call_id in traces:
                affected.update(self.db.execute("""
                    SELECT DISTINCT call_id FROM call_traces
                    WHERE trace_id = ? OR session_id = ? OR call_id = ?
                """, [trace_id, session_id, call_id]).fetchall())
            for job_id, _ in jobs:
                affected.update(self.db.execute("""
                    SELECT DISTINCT call_id FROM call_traces WHERE job_id = ?
                """, [job_id]).fetchall())
            for (call_id,) in affected:
                self._hide_call(call_id)
            for trace_id, session_id, call_id in traces:
                self._remove_trace_evidence(trace_id)
                self.db.execute("""
                    INSERT INTO deleted_traces VALUES (?, ?, ?, FALSE)
                    ON CONFLICT (trace_id) DO UPDATE SET
                        session_id = excluded.session_id, call_id = excluded.call_id, purged = FALSE
                """, [trace_id, session_id, call_id])
            for job_id, call_id in jobs:
                self.db.execute("DELETE FROM raw_logs WHERE pending_job_id = ?", [job_id])
                self.db.execute("""
                    INSERT INTO deleted_jobs VALUES (?, ?) ON CONFLICT (job_id) DO UPDATE SET call_id = excluded.call_id
                """, [job_id, call_id])
        self.purge_deleted()

    def purge_deleted(self, call_id: str | None = None) -> None:
        with self.read() as db:
            jobs = db.execute("""
                SELECT DISTINCT job_id FROM deleted_jobs JOIN deleted_traces USING (call_id)
                WHERE NOT purged AND (? IS NULL OR call_id = ?)
            """, [call_id, call_id]).fetchall()
            traces = db.execute("""
                SELECT trace_id FROM deleted_traces WHERE NOT purged AND (? IS NULL OR call_id = ?)
            """, [call_id, call_id]).fetchall()
        for (job_id,) in jobs:
            pending = self.pending_dir / pending_recording_key(job_id)
            with session_write_lock(pending), suppress(FileNotFoundError):
                shutil.rmtree(pending)
        purged_traces = []
        for (trace_id,) in traces:
            with _recording_lock(trace_id):
                settled = self._reconcile_trace_recordings(trace_id)
                try:
                    self.store.delete_prefix(f"{recording_namespace(trace_id)}/")
                except OSError:
                    logger.exception(f"Could not remove recordings for deleted trace {trace_id}")
                    continue
                chunks = get_sessions_base_dir(self.chunk_dir) / recording_namespace(trace_id)
                with session_write_lock(chunks), suppress(FileNotFoundError):
                    shutil.rmtree(chunks)
                if settled:
                    purged_traces.append((trace_id,))
        if purged_traces:
            with self.write():
                self.db.executemany(
                    "UPDATE deleted_traces SET purged = TRUE WHERE trace_id = ?", purged_traces,
                )


def _conversation(spans: list[StoredSpan]) -> bool:
    return any(span.payload.get("name") == "agent_session" for span in spans)


def _report_start(report: object) -> int | None:
    raw = report.get("audio_recording_started_at") if isinstance(report, dict) else None
    return timestamp_nano(timestamp_to_unix_nano(raw))


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()
