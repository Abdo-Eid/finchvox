"""Call membership tables in the same DuckDB connection as telemetry."""

from typing import TYPE_CHECKING
from uuid import uuid4

from finchvox.call_catalog import CallMatchConflict, TraceKey, TraceLink

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


class DuckDBCallCatalog:
    """Resolve call identity using a caller-owned connection.

    The caller serializes mutations and controls transactions. Registering a
    trace and writing its telemetry can therefore commit together.
    """

    def __init__(self, connection: "DuckDBPyConnection"):
        self._db = connection
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS call_traces (
                deployment_key VARCHAR NOT NULL,
                trace_id VARCHAR NOT NULL,
                call_id VARCHAR NOT NULL,
                session_id VARCHAR NOT NULL UNIQUE,
                job_id VARCHAR,
                conversation BOOLEAN NOT NULL,
                provisional BOOLEAN NOT NULL DEFAULT FALSE,
                replay_summary JSON,
                PRIMARY KEY (deployment_key, trace_id)
            )
        """)
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS ambiguous_call_jobs (
                deployment_key VARCHAR NOT NULL,
                job_id VARCHAR NOT NULL,
                PRIMARY KEY (deployment_key, job_id)
            )
        """)

    def _lookup(self, trace: TraceKey) -> TraceLink | None:
        row = self._db.execute(
            "SELECT call_id, session_id, job_id FROM call_traces WHERE deployment_key = ? AND trace_id = ?",
            [trace.deployment_key, trace.trace_id],
        ).fetchone()
        return TraceLink(*row) if row is not None else None

    def _anchor(self, deployment_key: str, job_id: str | None) -> tuple[str, str] | None:
        if job_id is None:
            return None
        return self._db.execute("""
            SELECT trace_id, call_id FROM call_traces
            WHERE deployment_key = ? AND job_id = ? AND conversation
        """, [deployment_key, job_id]).fetchone()

    def _insert(
        self, trace: TraceKey, call_id: str, job_id: str | None, session_id: str | None, *, conversation: bool,
        provisional: bool = False,
    ) -> TraceLink:
        alias = trace.trace_id if session_id is None else session_id
        if self._db.execute("SELECT 1 FROM call_traces WHERE session_id = ?", [alias]).fetchone():
            if session_id is not None:
                raise CallMatchConflict("Replay session ID already resolves to another trace")
            alias = uuid4().hex
        self._db.execute("""
            INSERT INTO call_traces (deployment_key, trace_id, call_id, session_id, job_id, conversation, provisional)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [trace.deployment_key, trace.trace_id, call_id, alias, job_id, conversation, provisional])
        return TraceLink(call_id, alias, job_id)

    def register_conversation(
        self,
        trace: TraceKey,
        *,
        job_id: str | None = None,
        continues_call_id: str | None = None,
        session_id: str | None = None,
    ) -> TraceLink:
        if continues_call_id is not None and not self._db.execute("""
            SELECT 1 FROM call_traces WHERE deployment_key = ? AND call_id = ? LIMIT 1
        """, [trace.deployment_key, continues_call_id]).fetchone():
            raise CallMatchConflict("Continuation must identify a call in the same deployment")

        existing = self._lookup(trace)
        if existing is not None:
            if existing.job_id is not None and job_id not in (None, existing.job_id):
                raise CallMatchConflict("Trace has a different job")
            if continues_call_id not in (None, existing.call_id):
                raise CallMatchConflict("Trace already belongs to a different call")
            if session_id not in (None, existing.session_id):
                raise CallMatchConflict("Trace already has a replay session ID")

        anchor = self._anchor(trace.deployment_key, job_id)
        if anchor is not None and anchor[0] != trace.trace_id:
            self._db.execute(
                "INSERT INTO ambiguous_call_jobs VALUES (?, ?) ON CONFLICT DO NOTHING",
                [trace.deployment_key, job_id],
            )
            raise CallMatchConflict("More than one conversation trace claims this job")

        if existing is None:
            call_id = continues_call_id if continues_call_id is not None else uuid4().hex
            return self._insert(trace, call_id, job_id, session_id, conversation=True)

        self._db.execute("""
            UPDATE call_traces SET conversation = TRUE, job_id = coalesce(?, job_id), provisional = FALSE
            WHERE deployment_key = ? AND trace_id = ?
              AND (NOT conversation OR (job_id IS NULL AND ? IS NOT NULL))
        """, [job_id, trace.deployment_key, trace.trace_id, job_id])
        return TraceLink(existing.call_id, existing.session_id, existing.job_id or job_id)

    def register_trace(
        self, trace: TraceKey, *, session_id: str | None = None, provisional: bool = False,
    ) -> TraceLink:
        existing = self._lookup(trace)
        if existing is not None:
            if session_id not in (None, existing.session_id):
                raise CallMatchConflict("Trace already has a replay session ID")
            if not provisional:
                self._db.execute("""
                    UPDATE call_traces SET provisional = FALSE WHERE deployment_key = ? AND trace_id = ? AND provisional
                """, [trace.deployment_key, trace.trace_id])
            return existing
        return self._insert(trace, uuid4().hex, None, session_id, conversation=False, provisional=provisional)

    def provisional_call(self, trace: TraceKey) -> str | None:
        row = self._db.execute("""
            SELECT call_id FROM call_traces WHERE deployment_key = ? AND trace_id = ? AND provisional
        """, [trace.deployment_key, trace.trace_id]).fetchone()
        return row[0] if row is not None else None

    def link_related_trace(self, trace: TraceKey, *, job_id: str | None = None) -> TraceLink | None:
        anchor = self._anchor(trace.deployment_key, job_id)
        if anchor is not None and self._db.execute("""
            SELECT 1 FROM ambiguous_call_jobs WHERE deployment_key = ? AND job_id = ?
        """, [trace.deployment_key, job_id]).fetchone():
            anchor = None

        existing = self._lookup(trace)
        if existing is not None:
            if existing.job_id is not None and job_id not in (None, existing.job_id):
                raise CallMatchConflict("Trace has a different job")
            if job_id is not None and existing.job_id is None and self.provisional_call(trace) is not None:
                if anchor is None:
                    return None
                self._db.execute("""
                    UPDATE call_traces SET call_id = ?, job_id = ?, provisional = FALSE
                    WHERE deployment_key = ? AND trace_id = ?
                """, [anchor[1], job_id, trace.deployment_key, trace.trace_id])
                return TraceLink(anchor[1], existing.session_id, job_id)
            if job_id != existing.job_id and anchor is not None and anchor[1] != existing.call_id:
                raise CallMatchConflict("Trace and job identify different calls")
            return existing
        if anchor is None:
            return None
        return self._insert(trace, anchor[1], job_id, None, conversation=False)

    def replay_trace(self, deployment_key: str, session_id: str) -> TraceKey | None:
        row = self._db.execute(
            "SELECT trace_id FROM call_traces WHERE deployment_key = ? AND session_id = ?",
            [deployment_key, session_id],
        ).fetchone()
        return TraceKey(deployment_key, row[0]) if row is not None else None

    def call_traces(self, deployment_key: str, call_id: str) -> set[TraceKey]:
        rows = self._db.execute(
            "SELECT trace_id FROM call_traces WHERE deployment_key = ? AND call_id = ?",
            [deployment_key, call_id],
        ).fetchall()
        return {TraceKey(deployment_key, trace_id) for (trace_id,) in rows}
