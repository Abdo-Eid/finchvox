"""Transactional capture and replay evidence for the local DuckDB store."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import wave
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock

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
from finchvox.call_catalog import CallMatchConflict, TraceKey
from finchvox.collector.audio_handler import recording_start
from finchvox.collector.config import FINALIZED_AUDIO_EXTENSIONS, get_sessions_base_dir
from finchvox.collector.livekit_recording import (
    PENDING_DIRECTORY,
    pending_recording_key,
)
from finchvox.collector.livekit_reports import livekit_job_id, livekit_report_job_id
from finchvox.collector.otlp_records import ExportUnavailable, log_record, span_record
from finchvox.duckdb_analysis import DuckDBAnalysis
from finchvox.duckdb_catalog import DuckDBCallCatalog
from finchvox.duckdb_documents import DuckDBDocumentStore
from finchvox.duckdb_spans import DuckDBSpanStore, StoredSpan
from finchvox.livekit_report import timestamp_to_unix_nano
from finchvox.session import SAFE_SESSION_ID, Session
from finchvox.session_lock import session_write_lock
from finchvox.trace_fields import timestamp_nano

DEPLOYMENT = "local"
_ARTIFACT_DIGEST = re.compile(r"[0-9a-f]{64}")


class DuckDBCapture:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.chunk_dir = data_dir / "pipecat"
        self.artifact_dir = data_dir / "recordings"
        self.staging_dir = data_dir / "recording-staging"
        self.pending_dir = data_dir / PENDING_DIRECTORY
        self.db = duckdb.connect(data_dir / "evidence.duckdb")
        self.lock = Lock()
        self.write_timing: Callable[[float, float, float], None] | None = None
        self.catalog = DuckDBCallCatalog(self.db)
        self.spans = DuckDBSpanStore(self.db)
        self.documents = DuckDBDocumentStore(self.db)
        self.analysis = DuckDBAnalysis(self.db)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS raw_logs (
                trace_id VARCHAR, identity VARCHAR PRIMARY KEY, payload JSON NOT NULL, pending_job_id VARCHAR
            );
            CREATE TABLE IF NOT EXISTS export_receipts (
                signal VARCHAR, digest VARCHAR, rejected BIGINT,
                PRIMARY KEY (signal, digest)
            );
            CREATE TABLE IF NOT EXISTS recording_refs (
                trace_id VARCHAR PRIMARY KEY, artifact VARCHAR, playback_start BIGINT
            );
            CREATE TABLE IF NOT EXISTS recording_receipts (
                trace_id VARCHAR, digest VARCHAR, PRIMARY KEY (trace_id, digest)
            );
            CREATE TABLE IF NOT EXISTS deleted_traces (
                trace_id VARCHAR PRIMARY KEY, session_id VARCHAR, call_id VARCHAR, purged BOOLEAN
            );
            CREATE TABLE IF NOT EXISTS deleted_jobs (job_id VARCHAR PRIMARY KEY, call_id VARCHAR);
            CREATE TABLE IF NOT EXISTS pending_trace_jobs (trace_id VARCHAR PRIMARY KEY, job_id VARCHAR)
        """)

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
        self.purge_deleted()
        with self.read() as db:
            referenced = set(db.execute("SELECT trace_id, artifact FROM recording_refs").fetchall())
        for path in self.artifact_dir.glob("*/*"):
            managed = path.name.startswith(".recording-") or (
                path.suffix in FINALIZED_AUDIO_EXTENSIONS and _ARTIFACT_DIGEST.fullmatch(path.stem)
            )
            if managed and path.is_file() and (path.parent.name, path.name) not in referenced:
                path.unlink(missing_ok=True)
        for path in self.staging_dir.glob(".audio-*"):
            if path.is_file():
                path.unlink(missing_ok=True)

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

    def deleted_job(self, job_id: str) -> bool:
        with self.read() as db:
            return db.execute("SELECT EXISTS (SELECT 1 FROM deleted_jobs WHERE job_id = ?)",
                              [job_id]).fetchone()[0]

    def _refresh(self, trace: TraceKey, session_id: str, *, spans_changed: bool = True) -> None:
        report = self.documents.current(trace, "report")
        spans = [span.payload for span in self.spans.read(trace)]
        self.analysis.replace(session_id, spans,
                              report.payload if report and isinstance(report.payload, dict) else None)
        if spans_changed:
            self._save_replay_summary(trace, session_id, spans)

    def _save_replay_summary(self, trace: TraceKey, session_id: str, spans: list[dict]) -> None:
        self.db.execute("""
            UPDATE call_traces SET replay_summary = ? WHERE deployment_key = ? AND trace_id = ?
        """, [_json(Session.summarize_spans(session_id, spans)), trace.deployment_key, trace.trace_id])

    def _write_traces(self, request, digest: str) -> int:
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
        for trace_id, spans in pending.items():
            trace = TraceKey(DEPLOYMENT, trace_id)
            prepared = self.spans.prepare_append(trace, spans)
            rejected += prepared.result.conflicts + prepared.result.rejected
            if prepared.accepted:
                prepared_traces.append((trace, prepared, _conversation(prepared.accepted)))

        # Run conversation anchors before related traces in the same export.
        for trace, prepared, conversation in sorted(prepared_traces, key=lambda item: not item[2]):
            trace_id, spans = trace.trace_id, prepared.accepted
            jobs = {job for span in spans if (job := livekit_job_id(span.payload))}
            job = next(iter(jobs)) if len(jobs) == 1 else None
            if conversation and not jobs:
                pending_job = self.db.execute(
                    "SELECT job_id FROM pending_trace_jobs WHERE trace_id = ?", [trace_id],
                ).fetchone()
                if pending_job is not None:
                    job = pending_job[0]
            if len(jobs) > 1 or self._retired(trace_id, job):
                rejected += len(spans)
                continue
            try:
                if conversation:
                    link = self.catalog.register_conversation(trace, job_id=job)
                elif job is not None:
                    link = self.catalog.link_related_trace(trace, job_id=job)
                else:
                    # Pipecat and ordinary OpenTelemetry traces are replayable
                    # without a LiveKit job. Keep known pending jobs unattached.
                    pending_job = self.db.execute(
                        "SELECT 1 FROM pending_trace_jobs WHERE trace_id = ?", [trace_id],
                    ).fetchone()
                    link = self.catalog.link_related_trace(trace) if pending_job else self.catalog.register_trace(trace)
            except CallMatchConflict:
                rejected += len(spans)
                continue
            self.spans.append_prepared(trace, prepared)
            if link is None and job is not None:
                self.db.execute("""
                    INSERT INTO pending_trace_jobs VALUES (?, ?) ON CONFLICT (trace_id) DO UPDATE
                    SET job_id = CASE WHEN pending_trace_jobs.job_id = excluded.job_id
                                      THEN excluded.job_id ELSE NULL END
                """, [trace_id, job])
            elif link is not None:
                self.db.execute("DELETE FROM pending_trace_jobs WHERE trace_id = ?", [trace_id])
                self._refresh(trace, link.session_id)
                self.analysis.advance()
                if conversation and job is not None:
                    anchored_jobs.add(job)
        for job in anchored_jobs:
            self._link_pending(job)
        self.db.execute("INSERT INTO export_receipts VALUES ('traces', ?, ?)", [digest, rejected])
        return rejected

    def _link_pending(self, job: str) -> None:
        trace_id = self._resolve_job(self.db, job)
        if trace_id is None:
            return
        self.db.execute(
            "UPDATE raw_logs SET trace_id = ?, pending_job_id = NULL WHERE pending_job_id = ?", [trace_id, job],
        )
        rows = self.db.execute("SELECT trace_id FROM pending_trace_jobs WHERE job_id = ?", [job]).fetchall()
        for (trace_id,) in rows:
            trace = TraceKey(DEPLOYMENT, trace_id)
            link = self.catalog.link_related_trace(trace, job_id=job)
            if link is not None:
                self._refresh(trace, link.session_id)
                self.db.execute("DELETE FROM pending_trace_jobs WHERE trace_id = ?", [trace_id])

    def export_traces(self, request) -> ExportTraceServiceResponse:
        digest = hashlib.sha256(request.SerializeToString(deterministic=True)).hexdigest()
        try:
            with self.write():
                rejected = self._receipt("traces", digest)
                if rejected is None:
                    rejected = self._write_traces(request, digest)
        except duckdb.Error as error:
            logger.exception("Could not commit OTLP spans")
            raise ExportUnavailable("Could not commit OTLP spans") from error
        response = ExportTraceServiceResponse()
        if rejected:
            response.partial_success.rejected_spans = rejected
            response.partial_success.error_message = "Some spans were invalid, conflicted, or belonged to a deleted call."
        return response

    def _write_logs(self, request, digest: str) -> int:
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
                    if not trace_id and job:
                        trace_id = self._resolve_job(self.db, job)
                    if not (trace_id or job) or self._retired(trace_id, job):
                        rejected += 1
                        continue
                    uid = next((attr.value.string_value for attr in log.attributes
                                if attr.key == "log.record.uid" and attr.value.string_value), None)
                    source = (record.get("resource"), record.get("instrumentation_scope"))
                    identity = (f"envelope:{digest}:{position}" if uid is None else
                                "source:" + _digest([source, uid]))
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

    def export_logs(self, request) -> ExportLogsServiceResponse:
        digest = hashlib.sha256(request.SerializeToString(deterministic=True)).hexdigest()
        try:
            with self.write():
                rejected = self._receipt("logs", digest)
                if rejected is None:
                    rejected = self._write_logs(request, digest)
        except duckdb.Error as error:
            logger.exception("Could not commit OTLP logs")
            raise ExportUnavailable("Could not commit OTLP logs") from error
        response = ExportLogsServiceResponse()
        if rejected:
            response.partial_success.rejected_log_records = rejected
            response.partial_success.error_message = "Some logs could not be matched to a trace or saved."
        return response

    @staticmethod
    def _resolve_job(db, job: str) -> str | None:
        row = db.execute("""
            SELECT trace_id FROM call_traces AS c
            WHERE deployment_key = ? AND job_id = ? AND conversation
              AND NOT EXISTS (
                SELECT 1 FROM ambiguous_call_jobs WHERE deployment_key = c.deployment_key AND job_id = c.job_id
              )
        """, [DEPLOYMENT, job]).fetchone()
        return row[0] if row is not None else None

    def resolve_recording(self, report: dict) -> str | None:
        with self.read() as db:
            return self._resolve_job(db, report["job_id"])

    def store_report(self, report: object, trace_id: str | None) -> str | None:
        job = livekit_report_job_id(report) if isinstance(report, dict) else None
        with self.write():
            if trace_id is None:
                trace_id = self._resolve_job(self.db, job) if job else None
                if trace_id is None:
                    return None
            if self._retired(trace_id):
                raise FileNotFoundError(trace_id)
            self._publish_report(TraceKey(DEPLOYMENT, trace_id), report)
        return trace_id

    def store_environment(self, trace_id: str, payload: object) -> None:
        with self.write():
            if self._retired(trace_id):
                raise FileNotFoundError(trace_id)
            self.documents.append(TraceKey(DEPLOYMENT, trace_id), "environment", payload)

    def _publish_report(self, trace: TraceKey, report: object) -> None:
        if self.documents.append(trace, "report", report) == "accepted":
            link = self.catalog.link_related_trace(trace)
            if link is not None:
                # Reports only contribute timings when the trace has no span measurements.
                if not self.analysis.uses_span_reply_timings(link.session_id):
                    self._refresh(trace, link.session_id, spans_changed=False)
                self.analysis.advance()

    def store_recording(self, trace_id: str, audio: Path) -> None:
        name = self._artifact_name(audio)
        trace = TraceKey(DEPLOYMENT, trace_id)
        with self.write():
            if self._retired(trace_id):
                raise FileNotFoundError(trace_id)
            report = self.documents.current(trace, "report")
            # This SDK endpoint only carries audio. A retry of the same bytes
            # must not pin them to a later report or replace newer audio.
            self._publish_audio(trace_id, audio, name, f"sdk:{name}",
                                _report_start(report.payload if report else None))

    def publish_recording(self, pending: Path, trace_id: str, report: dict) -> None:
        trace = TraceKey(DEPLOYMENT, trace_id)
        audio = next(pending.glob("audio.*"), None)
        name = self._artifact_name(audio) if audio is not None else None
        digest = _digest([report, name])
        try:
            with self.write():
                if self._retired(trace_id, report["job_id"]):
                    return
                if self._resolve_job(self.db, report["job_id"]) != trace_id:
                    raise OSError("Recording target changed before publication")
                if audio is not None:
                    self._publish_audio(trace_id, audio, name, digest, _report_start(report))
                self._publish_report(trace, report)
        except duckdb.Error as error:
            raise OSError("Could not commit pending LiveKit recording") from error

    @staticmethod
    def _artifact_name(audio: Path) -> str:
        with audio.open("rb") as source:
            return f"{hashlib.file_digest(source, 'sha256').hexdigest()}{audio.suffix}"

    def _publish_audio(self, trace_id: str, audio: Path, name: str, digest: str, start: int | None) -> None:
        if not self.db.execute("SELECT 1 FROM recording_receipts WHERE trace_id = ? AND digest = ?",
                               [trace_id, digest]).fetchone():
            self._write_artifact(audio, self.artifact_dir / trace_id / name)
            self.db.execute("""
                INSERT INTO recording_refs VALUES (?, ?, ?)
                ON CONFLICT (trace_id) DO UPDATE
                SET artifact = excluded.artifact, playback_start = excluded.playback_start
            """, [trace_id, name, start])
            self.db.execute("INSERT INTO recording_receipts VALUES (?, ?)", [trace_id, digest])

    @staticmethod
    def _write_artifact(source: Path, destination: Path) -> None:
        if destination.exists():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Close the writable handle before replacing the file on Windows.
        staged = tempfile.NamedTemporaryFile(  # noqa: SIM115 - close before replacing on Windows
            dir=destination.parent, prefix=".recording-", delete=False,
        )
        temp_path = Path(staged.name)
        try:
            with staged, source.open("rb") as audio:
                shutil.copyfileobj(audio, staged)
                staged.flush()
                os.fsync(staged.fileno())
            temp_path.replace(destination)
        finally:
            temp_path.unlink(missing_ok=True)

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
        trace_id = next(iter(trace_ids), session.session_id)
        if not isinstance(trace_id, str) or not SAFE_SESSION_ID.fullmatch(trace_id):
            raise ValueError("Invalid archive trace ID")
        trace = TraceKey(DEPLOYMENT, trace_id)
        spans = [StoredSpan(payload, f"{index:012}") for index, payload in enumerate(payloads)]
        jobs = {job for span in payloads if (job := livekit_job_id(span))}
        job = next(iter(jobs)) if len(jobs) == 1 and _conversation(spans) else None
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
            with self.write():
                if self._retired(trace_id, job) or self.db.execute(
                    "SELECT 1 FROM deleted_traces WHERE session_id = ?", [session.session_id],
                ).fetchone():
                    raise ValueError("Cannot import a deleted call")
                known = self.catalog.replay_trace(DEPLOYMENT, session.session_id)
                if known is not None:
                    if known != trace:
                        raise ValueError("Archive trace does not match the saved session")
                    self._remove_trace_evidence(trace_id)
                if job:
                    link = self.catalog.register_conversation(trace, job_id=job, session_id=session.session_id)
                else:
                    link = self.catalog.register_trace(trace, session_id=session.session_id)
                result = self.spans.append(trace, spans)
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
                if audio is not None:
                    name = self._artifact_name(audio)
                    self._publish_audio(trace_id, audio, name, _digest(["archive", name, start]),
                                        timestamp_nano(start))
                self._refresh(trace, link.session_id)
                if job:
                    self._link_pending(job)
                self.analysis.advance()
        finally:
            if merged is not None:
                merged.unlink(missing_ok=True)

    def _import_logs(self, trace_id: str, logs: list[dict]) -> None:
        rows = [
            {"identity": f"archive:{trace_id}:{position:012}", "payload": _json(record)}
            for position, record in enumerate(logs)
        ]
        self.db.execute("""
            INSERT INTO raw_logs (trace_id, identity, payload)
            SELECT ?, unnest(?::STRUCT(identity VARCHAR, payload JSON)[], recursive := true)
        """, [trace_id, rows])

    def delete(self, session_id: str) -> None:
        with self.write():
            call = self.db.execute(
                "SELECT call_id FROM call_traces WHERE deployment_key = ? AND session_id = ?",
                [DEPLOYMENT, session_id],
            ).fetchone()
            if call is None:
                pending = self.db.execute(
                    "SELECT call_id FROM deleted_traces WHERE session_id = ? AND NOT purged", [session_id],
                ).fetchone()
                if pending is None:
                    raise FileNotFoundError(session_id)
                call = pending
            else:
                self._hide_call(call[0])
        self.purge_deleted(call[0])

    def _hide_call(self, call_id: str) -> None:
        rows = self.db.execute("""
            SELECT trace_id, session_id, job_id, conversation FROM call_traces
            WHERE deployment_key = ? AND call_id = ?
        """, [DEPLOYMENT, call_id]).fetchall()
        for trace_id, session_id, job_id, conversation in rows:
            if conversation and job_id and self._resolve_job(self.db, job_id) == trace_id:
                self.db.execute("INSERT INTO deleted_jobs VALUES (?, ?) ON CONFLICT DO NOTHING", [job_id, call_id])
                self.db.execute("DELETE FROM raw_logs WHERE pending_job_id = ?", [job_id])
            self.db.execute("INSERT INTO deleted_traces VALUES (?, ?, ?, FALSE)", [trace_id, session_id, call_id])
            self.analysis.delete(session_id)
            self._remove_trace_evidence(trace_id)
        self.db.execute("DELETE FROM call_traces WHERE deployment_key = ? AND call_id = ?", [DEPLOYMENT, call_id])
        self.analysis.advance()

    def _remove_trace_evidence(self, trace_id: str) -> None:
        for table in (
            "raw_spans", "raw_logs", "document_revisions", "recording_refs",
            "recording_receipts", "pending_trace_jobs",
        ):
            self.db.execute(f"DELETE FROM {table} WHERE trace_id = ?", [trace_id])

    def write_deletion_ledger(self, destination: Path) -> None:
        """Export tombstones separately from the older backup they protect."""
        with self.read() as db:
            ledger = {
                "version": 1,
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
        if ledger.get("version") != 1:
            raise ValueError("Unrecognized deletion ledger version")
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
                    WHERE deployment_key = ? AND (trace_id = ? OR session_id = ? OR call_id = ?)
                """, [DEPLOYMENT, trace_id, session_id, call_id]).fetchall())
            for job_id, _ in jobs:
                affected.update(self.db.execute("""
                    SELECT DISTINCT call_id FROM call_traces WHERE deployment_key = ? AND job_id = ?
                """, [DEPLOYMENT, job_id]).fetchall())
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
        for (trace_id,) in traces:
            with suppress(FileNotFoundError):
                shutil.rmtree(self.artifact_dir / trace_id)
            chunks = get_sessions_base_dir(self.chunk_dir) / trace_id
            with session_write_lock(chunks), suppress(FileNotFoundError):
                shutil.rmtree(chunks)
        if traces:
            with self.write():
                self.db.executemany("UPDATE deleted_traces SET purged = TRUE WHERE trace_id = ?", traces)


def _conversation(spans: list[StoredSpan]) -> bool:
    return any(span.payload.get("name") == "agent_session" for span in spans)


def _report_start(report: object) -> int | None:
    raw = report.get("audio_recording_started_at") if isinstance(report, dict) else None
    if type(raw) is int and raw >= 10**17:
        return timestamp_nano(raw)
    return timestamp_nano(timestamp_to_unix_nano(raw))


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()
