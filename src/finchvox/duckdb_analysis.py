"""Analysis projections published in the same transaction as DuckDB evidence."""

import hashlib
import json
import time
from dataclasses import astuple
from itertools import chain
from uuid import uuid4

import duckdb

from finchvox.analysis_records import build_analysis_records
from finchvox.analysis_schema import SCHEMA, TABLES

# Raise when the rows change meaning without their layout changing, for example
# a new way of computing a column. A layout change is detected on its own.
ANALYSIS_VERSION = 1
_TABLES = {table.name: table for table in TABLES}
_TURN_FIELDS = ", ".join(_TABLES["turns"].columns)


def table_layout(db, schema: str) -> str:
    """Digest the column layout of every table in one schema."""
    rows = db.execute("""
        SELECT table_name, column_name, ordinal_position, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_catalog = current_database() AND table_schema = ?
        ORDER BY table_name, ordinal_position
    """, [schema]).fetchall()
    text = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _create_tables(db) -> None:
    db.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS {SCHEMA}.index_state (
            singleton BOOLEAN PRIMARY KEY CHECK (singleton), revision VARCHAR, reconciled_at BIGINT,
            analysis_version INTEGER NOT NULL
        )
    """)
    for table in TABLES:
        db.execute(table.ddl())


def _expected_layout() -> str:
    with duckdb.connect() as scratch:
        _create_tables(scratch)
        return table_layout(scratch, SCHEMA)


def analysis_outdated(db) -> bool:
    """Whether the saved analysis tables differ from what this build writes."""
    try:
        version = db.execute(f"SELECT analysis_version FROM {SCHEMA}.index_state").fetchone()
    except (duckdb.CatalogException, duckdb.BinderException):
        return True
    return version != (ANALYSIS_VERSION,) or table_layout(db, SCHEMA) != _expected_layout()


def drop_analysis_tables(db) -> None:
    db.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")


class DuckDBAnalysis:
    def __init__(self, db):
        self.db = db
        _create_tables(db)
        db.execute(
            f"INSERT INTO {SCHEMA}.index_state VALUES (TRUE, ?, ?, ?) ON CONFLICT DO NOTHING",
            [uuid4().hex, time.time_ns(), ANALYSIS_VERSION],
        )

    def advance(self) -> None:
        self.db.execute(
            f"UPDATE {SCHEMA}.index_state SET revision = ?, reconciled_at = ?", [uuid4().hex, time.time_ns()],
        )

    def delete(self, session_id: str) -> None:
        # All projection rows publish with the trace row. New traces need no
        # DELETE statements against the larger tables.
        if self.db.execute(
            f"DELETE FROM {SCHEMA}.traces WHERE session_id = ? RETURNING session_id", [session_id],
        ).fetchone():
            for table in ("spans", "turns", "measurements"):
                self.db.execute(f"DELETE FROM {SCHEMA}.{table} WHERE session_id = ?", [session_id])

    def replace(
        self, session_id: str, spans: list[dict], report: object, *, only_if_reply_changed: bool = False,
    ) -> bool:
        records = build_analysis_records(session_id, spans, report if isinstance(report, dict) else None)
        turns = [astuple(row) for row in records.turns] if records else []
        if only_if_reply_changed:
            # A report changes reply timings and estimates, which live on the turn rows.
            existing = self.db.execute(
                f"SELECT {_TURN_FIELDS} FROM {SCHEMA}.turns WHERE session_id = ? ORDER BY turn_index",
                [session_id],
            ).fetchall()
            if turns == existing:
                return False
        self.delete(session_id)
        if records is None:
            return False
        self._insert("traces", [astuple(records.trace)])
        self._insert("turns", turns)
        self._insert("spans", [astuple(row) for row in records.spans])
        self._insert("measurements", [astuple(row) for row in records.measurements])
        return True

    def _insert(self, table: str, rows: list[tuple]) -> None:
        if rows:
            columns = ", ".join(_TABLES[table].columns)
            row_parameters = "(" + ", ".join("?" for _ in rows[0]) + ")"
            values = ", ".join([row_parameters] * len(rows))
            self.db.execute(
                f"INSERT INTO {SCHEMA}.{table} ({columns}) VALUES {values}", list(chain.from_iterable(rows)),
            )
