"""Analysis projections published in the same transaction as DuckDB evidence."""

import time
from dataclasses import astuple, fields
from itertools import chain
from uuid import uuid4

from finchvox.analysis_records import (
    ReplyRecord,
    SessionRecord,
    SpanRecord,
    build_analysis_records,
)

_REPLY_FIELDS = ", ".join(field.name for field in fields(ReplyRecord))
_SESSION_FIELDS = ", ".join(field.name for field in fields(SessionRecord))
_SPAN_FIELDS = ", ".join(field.name for field in fields(SpanRecord))


class DuckDBAnalysis:
    def __init__(self, db):
        self.db = db
        db.execute("""
            CREATE TABLE IF NOT EXISTS index_state (
                singleton BOOLEAN PRIMARY KEY CHECK (singleton), revision VARCHAR, reconciled_at BIGINT
            );
            CREATE TABLE IF NOT EXISTS sessions (
                session_id VARCHAR PRIMARY KEY, start_time BIGINT, duration_ms DOUBLE,
                service_name VARCHAR, service_version VARCHAR, deployment_id VARCHAR,
                agent_turn_count BIGINT, measured_reply_count BIGINT, reply_timing_source VARCHAR,
                max_reply_latency_ms DOUBLE, max_reply_span_id VARCHAR, tool_error_count BIGINT
            );
            CREATE TABLE IF NOT EXISTS replies (
                session_id VARCHAR, reply_index BIGINT, measured_at BIGINT, reply_latency_ms DOUBLE,
                source VARCHAR, span_id VARCHAR, service_name VARCHAR, service_version VARCHAR,
                deployment_id VARCHAR, PRIMARY KEY (session_id, reply_index)
            );
            CREATE TABLE IF NOT EXISTS spans (
                session_id VARCHAR, span_id VARCHAR, parent_span_id VARCHAR, name VARCHAR, category VARCHAR,
                start_time BIGINT, relative_time_ms DOUBLE, duration_ms DOUBLE, first_output_ms DOUBLE,
                is_error BOOLEAN, hidden BOOLEAN, tool_name VARCHAR, service_name VARCHAR,
                service_version VARCHAR, deployment_id VARCHAR, turn_timings VARCHAR,
                PRIMARY KEY (session_id, span_id)
            )
        """)
        db.execute("INSERT INTO index_state VALUES (TRUE, ?, ?) ON CONFLICT DO NOTHING", [uuid4().hex, time.time_ns()])

    def advance(self) -> None:
        self.db.execute("UPDATE index_state SET revision = ?, reconciled_at = ?", [uuid4().hex, time.time_ns()])

    def delete(self, session_id: str) -> None:
        # All projection rows publish with the session row. New sessions need
        # no DELETE statements against the larger evidence tables.
        if self.db.execute("DELETE FROM sessions WHERE session_id = ? RETURNING session_id",
                           [session_id]).fetchone():
            for table in ("spans", "replies"):
                self.db.execute(f"DELETE FROM {table} WHERE session_id = ?", [session_id])

    def replace(
        self, session_id: str, spans: list[dict], report: object, *, only_if_reply_changed: bool = False,
    ) -> bool:
        records = build_analysis_records(session_id, spans, report if isinstance(report, dict) else None)
        replies = [astuple(row) for row in records.replies] if records else []
        if only_if_reply_changed:
            existing = self.db.execute(
                f"SELECT {_REPLY_FIELDS} FROM replies WHERE session_id = ? ORDER BY reply_index",
                [session_id],
            ).fetchall()
            if replies == existing:
                return False
        self.delete(session_id)
        if records is None:
            return False
        self._insert("sessions", _SESSION_FIELDS, [astuple(records.session)])
        self._insert("replies", f"session_id, {_REPLY_FIELDS}", [(session_id, *row) for row in replies])
        self._insert("spans", f"session_id, {_SPAN_FIELDS}", [(session_id, *astuple(row)) for row in records.spans])
        return True

    def uses_span_reply_timings(self, session_id: str) -> bool:
        return self.db.execute(
            "SELECT reply_timing_source FROM sessions WHERE session_id = ?", [session_id],
        ).fetchone() == ("span",)

    def _insert(self, table: str, columns: str, rows: list[tuple]) -> None:
        if rows:
            row_parameters = "(" + ", ".join("?" for _ in rows[0]) + ")"
            values = ", ".join([row_parameters] * len(rows))
            self.db.execute(f"INSERT INTO {table} ({columns}) VALUES {values}", list(chain.from_iterable(rows)))
