"""Raw span storage using the same connection and transaction as the call catalog."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

from finchvox.call_catalog import TraceKey
from finchvox.trace_fields import timestamp_nano

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


@dataclass(frozen=True)
class StoredSpan:
    payload: dict
    archive_key: str | None = None


@dataclass(frozen=True)
class SpanAppendResult:
    accepted: int
    duplicates: int
    conflicts: int
    rejected: int


@dataclass(frozen=True)
class PreparedSpans:
    accepted: list[StoredSpan]
    rows: list[dict]
    result: SpanAppendResult


class DuckDBSpanStore:
    """Write and read raw spans within the caller's publication transaction."""

    def __init__(self, connection: "DuckDBPyConnection"):
        self._db = connection
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS raw_spans (
                deployment_key VARCHAR NOT NULL,
                trace_id VARCHAR NOT NULL,
                record_kind VARCHAR NOT NULL,
                record_id VARCHAR NOT NULL,
                start_ns BIGINT,
                payload JSON NOT NULL,
                payload_digest VARCHAR NOT NULL,
                PRIMARY KEY (deployment_key, trace_id, record_kind, record_id)
            )
        """)

    def append(
        self, trace: TraceKey, spans: Iterable[StoredSpan], *, source_trace_id: str | None = None,
    ) -> SpanAppendResult:
        """Accept the first copy of each span identity and report every other outcome."""
        prepared = self.prepare_append(trace, spans, source_trace_id=source_trace_id)
        self.append_prepared(trace, prepared)
        return prepared.result

    def prepare_append(
        self, trace: TraceKey, spans: Iterable[StoredSpan], *, source_trace_id: str | None = None,
    ) -> PreparedSpans:
        """Classify the evidence before publishing it in the same writer transaction."""
        known = {
            (kind, record_id): payload_digest
            for kind, record_id, payload_digest in self._db.execute("""
                SELECT record_kind, record_id, payload_digest
                FROM raw_spans WHERE deployment_key = ? AND trace_id = ?
            """, [trace.deployment_key, trace.trace_id]).fetchall()
        }
        duplicates = conflicts = rejected = 0
        accepted = []
        rows = []
        for span in spans:
            span_id = span.payload.get("span_id_hex")
            recorded_trace = span.payload.get("trace_id_hex")
            if (recorded_trace is not None and recorded_trace != (source_trace_id or trace.trace_id)
                    or span_id is not None and not isinstance(span_id, str)
                    or not (span_id or span.archive_key)):
                rejected += 1
                continue

            kind, record_id = ("span", span_id) if span_id else ("archive", span.archive_key)
            try:
                start_ns = timestamp_nano(span.payload.get("start_time_unix_nano"))
                payload = json.dumps(span.payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                rejected += 1
                continue

            digest = sha256(payload.encode()).hexdigest()
            previous = known.get((kind, record_id))
            if previous is None:
                known[kind, record_id] = digest
                accepted.append(span)
                rows.append({
                    "record_kind": kind, "record_id": record_id, "start_ns": start_ns,
                    "payload": payload, "payload_digest": digest,
                })
            elif previous == digest:
                duplicates += 1
            else:
                conflicts += 1

        return PreparedSpans(accepted, rows, SpanAppendResult(len(rows), duplicates, conflicts, rejected))

    def append_prepared(self, trace: TraceKey, prepared: PreparedSpans) -> None:
        if prepared.rows:
            self._db.execute("""
                INSERT INTO raw_spans (
                    deployment_key, trace_id, record_kind, record_id, start_ns, payload, payload_digest
                )
                SELECT ?, ?, unnest(?::STRUCT(
                    record_kind VARCHAR, record_id VARCHAR, start_ns BIGINT, payload JSON, payload_digest VARCHAR
                )[], recursive := true)
            """, [trace.deployment_key, trace.trace_id, prepared.rows])

    def read(self, trace: TraceKey) -> list[StoredSpan]:
        return self.read_from(self._db, trace)

    @staticmethod
    def read_from(db, trace: TraceKey) -> list[StoredSpan]:
        return [
            StoredSpan(json.loads(payload), record_id if kind == "archive" else None)
            for kind, record_id, payload in db.execute("""
                SELECT record_kind, record_id, payload
                FROM raw_spans
                WHERE deployment_key = ? AND trace_id = ?
                ORDER BY start_ns NULLS LAST,
                         CASE WHEN record_kind = 'span' THEN record_id ELSE '' END, record_id
            """, [trace.deployment_key, trace.trace_id]).fetchall()
        ]
