"""Analysis projections published in the same transaction as DuckDB evidence."""

import time
from dataclasses import astuple
from itertools import chain
from uuid import uuid4

from finchvox.analysis_records import build_analysis_records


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

    def replace(self, session_id: str, spans: list[dict], report: dict | None) -> None:
        records = build_analysis_records(session_id, spans, report)
        self.delete(session_id)
        if records is None:
            return
        self.db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", astuple(records.session))
        self._insert("replies", [(session_id, *astuple(row)) for row in records.replies])
        self._insert("spans", [(session_id, *astuple(row)) for row in records.spans])

    def uses_span_reply_timings(self, session_id: str) -> bool:
        return self.db.execute(
            "SELECT reply_timing_source FROM sessions WHERE session_id = ?", [session_id],
        ).fetchone() == ("span",)

    def _insert(self, table: str, rows: list[tuple]) -> None:
        if rows:
            row_parameters = "(" + ", ".join("?" for _ in rows[0]) + ")"
            values = ", ".join([row_parameters] * len(rows))
            self.db.execute(f"INSERT INTO {table} VALUES {values}", list(chain.from_iterable(rows)))
