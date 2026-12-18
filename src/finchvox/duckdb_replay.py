"""Read committed session evidence and recordings."""

import json
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from finchvox.audio_utils import find_chunks, find_finalized_audio
from finchvox.call_catalog import TraceKey
from finchvox.collector.config import get_sessions_base_dir
from finchvox.duckdb_capture import DEPLOYMENT, DuckDBCapture
from finchvox.duckdb_documents import DuckDBDocumentStore
from finchvox.duckdb_spans import DuckDBSpanStore
from finchvox.recording_store import Recording, recording_from_path, recording_namespace
from finchvox.session import Session
from finchvox.session_repository import PaginatedSessions, paginate_sessions

# Join a trace `c` that is linked to a call only by its job ID to that call's
# conversation trace `a`. LiveKit Agents 1.9 starts job_shutdown in such a trace.
_ANCHOR_JOIN = (
    "NOT c.conversation AND a.conversation AND a.deployment_key = c.deployment_key AND a.job_id = c.job_id"
)


class DuckDBSession(Session):
    def __init__(self, session_id, spans, logs, report, environment, exceptions, recording, start,
                 chunk_session, *, load_metadata, related_spans=(), related_logs=None):
        self._spans = spans
        self._logs = logs
        # Linked traces show in the replay but stay out of the ZIP, which holds one trace.
        self._replay_spans = [*spans, *related_spans]
        self._replay_logs = related_logs if related_logs is not None else logs
        self._report = report
        self._environment = environment
        self._exceptions = exceptions
        self._recording = recording
        self._chunk_session = chunk_session
        self.recording_start = start
        super().__init__(Path(session_id), load_metadata=load_metadata)

    def _read_spans(self) -> list[dict]:
        return self.get_spans()

    def get_spans(self) -> list[dict]:
        return self._spans

    def _load_log_count(self):
        self._log_count = len(self._logs)

    def get_logs(self) -> list[dict]:
        return self._logs

    def replay_spans(self) -> list[dict]:
        return self._replay_spans

    def replay_logs(self) -> list[dict]:
        return self._replay_logs

    def get_exceptions(self) -> list[dict]:
        return self._exceptions.payload if self._exceptions is not None else []

    @property
    def has_report(self) -> bool:
        return self._report is not None

    def read_raw_report(self) -> object:
        return self._report.payload

    def livekit_report(self) -> dict | None:
        report = self.read_raw_report() if self.has_report else None
        return report if isinstance(report, dict) else None

    @property
    def has_environment(self) -> bool:
        return self._environment is not None

    def read_environment(self) -> object:
        if not self.has_environment:
            raise FileNotFoundError(self.session_id)
        return self._environment.payload

    def get_audio_size_bytes(self) -> int | None:
        if self._recording is not None:
            try:
                return self._recording.size()
            except FileNotFoundError:
                return None
        if self._chunk_session is None:
            return None
        chunks = find_chunks(self._chunk_session.parent, self._chunk_session.name)
        return sum(path.stat().st_size for _, path in chunks) if chunks else None

    def finalized_recording(self) -> Recording | None:
        """Return the recording read in the same snapshot as this session's report and start."""
        return self._recording

    def to_zip(self):
        output = tempfile.TemporaryFile()  # noqa: SIM115 - closed by the response
        prefix = self.session_id
        try:
            with ZipFile(output, "w", ZIP_DEFLATED) as archive:
                for name, records in (("trace", self._spans), ("logs", self._logs), ("exceptions", self.get_exceptions())):
                    archive.writestr(f"{prefix}/{name}_{prefix}.jsonl",
                                     "".join(json.dumps(record) + "\n" for record in records))
                if self.has_report:
                    archive.writestr(f"{prefix}/livekit_report.json", json.dumps(self.read_raw_report()))
                if self.has_environment:
                    archive.writestr(f"{prefix}/environment_{prefix}.json", json.dumps(self.read_environment()))
                if self._recording is not None:
                    with tempfile.TemporaryDirectory() as staging:
                        audio = Path(staging) / f"audio{self._recording.suffix}"
                        self._recording.save(audio)
                        archive.write(audio, f"{prefix}/audio{self._recording.suffix}")
                    archive.writestr(f"{prefix}/recording_start.json", json.dumps(self.recording_start))
                elif self._chunk_session is not None and (audio := self._chunk_session / "audio").is_dir():
                    for path in audio.glob("chunk_*"):
                        if path.is_file():
                            archive.write(path, f"{prefix}/audio/{path.name}")
            output.seek(0)
        except BaseException:
            output.close()
            raise
        return output


class DuckDBReplay:
    def __init__(self, capture: DuckDBCapture):
        self.capture = capture
        self.chunk_sessions = get_sessions_base_dir(capture.chunk_dir)

    @staticmethod
    def _published_trace(db, session_id: str) -> tuple[str, str | None, int | None, str, str] | None:
        """The trace to replay for a session ID, with its recording.

        A trace linked to a call by job ID only (such as LiveKit 1.9's separate
        job_shutdown trace) resolves to the call's conversation trace, so an
        address saved for it opens the whole call.
        """
        return db.execute(f"""
            WITH target AS (
                SELECT coalesce(a.trace_id, c.trace_id) AS trace_id,
                       coalesce(a.deployment_key, c.deployment_key) AS deployment_key,
                       coalesce(a.session_id, c.session_id) AS session_id
                FROM call_traces AS c LEFT JOIN call_traces AS a ON {_ANCHOR_JOIN}
                WHERE c.session_id = ?
            )
            SELECT t.trace_id, r.artifact, r.playback_start, t.deployment_key, t.session_id
            FROM target AS t LEFT JOIN recording_refs AS r ON t.trace_id = r.trace_id
        """, [session_id]).fetchone()

    @staticmethod
    def _logs(db, trace_ids: list[str]) -> list[dict]:
        return [json.loads(payload) for (payload,) in db.execute("""
            SELECT payload FROM raw_logs WHERE list_contains(?, trace_id)
            ORDER BY coalesce(try_cast(payload->>'time_unix_nano' AS BIGINT),
                              try_cast(payload->>'observed_time_unix_nano' AS BIGINT)) NULLS LAST, identity
        """, [trace_ids]).fetchall()]

    def _open(self, db, session_id: str, *, load_metadata: bool) -> DuckDBSession | None:
        row = self._published_trace(db, session_id)
        if row is None:
            return None
        trace_id, artifact, start, deployment, session_id = row
        chunk_session = self.chunk_sessions / recording_namespace(trace_id)
        trace = TraceKey(deployment, trace_id)
        spans = [span.payload for span in DuckDBSpanStore.read_from(db, trace)]
        related = [related_id for (related_id,) in db.execute(f"""
            SELECT c.trace_id FROM call_traces AS a JOIN call_traces AS c ON {_ANCHOR_JOIN}
            WHERE a.deployment_key = ? AND a.trace_id = ? ORDER BY c.trace_id
        """, [deployment, trace_id]).fetchall()]
        related_spans = [
            span.payload for related_id in related
            for span in DuckDBSpanStore.read_from(db, TraceKey(deployment, related_id))
        ]
        return DuckDBSession(
            session_id, spans, self._logs(db, [trace_id]),
            DuckDBDocumentStore.current_from(db, trace, "report"),
            DuckDBDocumentStore.current_from(db, trace, "environment"),
            DuckDBDocumentStore.current_from(db, trace, "exceptions"),
            self._recording(trace_id, artifact),
            start, chunk_session, load_metadata=load_metadata,
            related_spans=related_spans,
            related_logs=self._logs(db, [trace_id, *related]) if related else None,
        )

    def _recording(self, trace_id: str, artifact: str | None) -> Recording | None:
        if artifact is not None:
            return self.capture.store.recording(trace_id, artifact)
        finalized = find_finalized_audio(self.chunk_sessions / recording_namespace(trace_id))
        return recording_from_path(finalized) if finalized is not None else None

    def open(self, session_id: str, *, load_metadata: bool = True) -> DuckDBSession | None:
        with self.capture.read() as db:
            return self._open(db, session_id, load_metadata=load_metadata)

    def trace_recording_start(self, session: Session) -> int | None:
        assert isinstance(session, DuckDBSession)
        return session.recording_start

    def read_spans(self, session_id: str) -> list[dict]:
        session = self.open(session_id, load_metadata=False)
        return session.get_spans() if session is not None else []

    def recording_match_evidence(self, session_id: str) -> tuple[list[dict], str]:
        with self.capture.read() as db:
            row = self._published_trace(db, session_id)
            if row is None:
                return [], DEPLOYMENT
            trace = TraceKey(row[3], row[0])
            return [span.payload for span in DuckDBSpanStore.read_from(db, trace)], trace.deployment_key

    def read_environment(self, session_id: str) -> object:
        session = self.open(session_id, load_metadata=False)
        if session is None:
            raise FileNotFoundError(session_id)
        return session.read_environment()

    def finalized_recording(self, session_id: str) -> Recording | None:
        with self.capture.read() as db:
            row = self._published_trace(db, session_id)
        if row is None:
            return None
        trace_id, artifact, *_ = row
        return self._recording(trace_id, artifact)

    def audio_chunks(self, session_id: str) -> list[tuple[int, Path]] | None:
        with self.capture.read() as db:
            row = self._published_trace(db, session_id)
        if row is None:
            return None
        namespace = recording_namespace(row[0])
        if not (self.chunk_sessions / namespace / "audio").is_dir():
            return None
        return find_chunks(self.chunk_sessions, namespace)

    def import_zip(self, upload, max_upload_bytes):
        with tempfile.TemporaryDirectory(dir=self.capture.artifact_dir.parent, prefix=".archive-") as staging:
            session, error = Session.extract_zip(upload, Path(staging), max_upload_bytes)
            if error:
                return None, error
            try:
                self.capture.import_archive(session)
            except ValueError as error:
                return None, str(error)
        imported = self.open(session.session_id, load_metadata=False)
        return (imported, None) if imported is not None else (None, "The call was deleted during import")

    def _load_all_sessions(self) -> list[dict]:
        sessions = []
        has_chunks = self.chunk_sessions.exists()
        with self.capture.read() as db:
            # One row per call: a trace linked to a listed conversation trace
            # is shown inside that call's replay, and its logs count there.
            db.execute(f"""
                WITH log_counts AS (
                    SELECT trace_id, count(*) AS log_count FROM raw_logs GROUP BY trace_id
                ), linked AS (
                    SELECT a.trace_id AS anchor_id, c.trace_id
                    FROM call_traces AS c JOIN call_traces AS a ON {_ANCHOR_JOIN}
                    WHERE a.replay_summary IS NOT NULL
                ), linked_logs AS (
                    SELECT anchor_id AS trace_id, sum(log_count) AS log_count
                    FROM linked JOIN log_counts USING (trace_id) GROUP BY anchor_id
                )
                SELECT c.trace_id, r.artifact, r.size_bytes, c.replay_summary,
                       coalesce(l.log_count, 0) + coalesce(k.log_count, 0)
                FROM call_traces AS c
                LEFT JOIN log_counts AS l USING (trace_id)
                LEFT JOIN linked_logs AS k USING (trace_id)
                LEFT JOIN recording_refs AS r USING (trace_id)
                WHERE c.replay_summary IS NOT NULL AND c.trace_id NOT IN (SELECT trace_id FROM linked)
            """)
            while rows := db.fetchmany(64):
                for trace_id, artifact, size_bytes, summary, log_count in rows:
                    chunk_session = self.chunk_sessions / recording_namespace(trace_id) if has_chunks else None
                    try:
                        if artifact is not None:
                            audio_bytes = size_bytes
                            if audio_bytes is None and self.capture.store.local_root is not None:
                                audio_bytes = self.capture.store.recording(trace_id, artifact).size()
                        elif chunk_session is not None and (finalized := find_finalized_audio(chunk_session)) is not None:
                            audio_bytes = finalized.stat().st_size
                        elif chunk_session is not None:
                            chunks = find_chunks(self.chunk_sessions, recording_namespace(trace_id))
                            audio_bytes = sum(path.stat().st_size for _, path in chunks) if chunks else None
                        else:
                            audio_bytes = None
                    except FileNotFoundError:
                        audio_bytes = None  # A recording can disappear during deletion.
                    sessions.append({
                        **json.loads(summary),
                        "log_count": log_count,
                        "audio_size_mb": Session.audio_size_mb(audio_bytes),
                    })
        return sorted(sessions, key=lambda session: (-(session["start_time"] or 0), session["session_id"]))

    def delete(self, session_id: str) -> bool:
        return self.capture.delete(session_id)

    def list_all(self) -> list[dict]:
        """Every saved call, newest first, as the sessions list shows them."""
        return self._load_all_sessions()

    def list_paginated(self, page: int = 1) -> PaginatedSessions:
        return paginate_sessions(self._load_all_sessions(), str(self.capture.artifact_dir.parent), page)
