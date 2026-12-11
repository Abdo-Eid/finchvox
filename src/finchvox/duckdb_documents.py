"""Versioned LiveKit reports and environment snapshots in DuckDB."""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from finchvox.call_catalog import TraceKey

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

DocumentKind = Literal["report", "environment", "exceptions"]
DocumentWrite = Literal["accepted", "duplicate", "conflict"]


@dataclass(frozen=True)
class DocumentRevision:
    payload: object


class DuckDBDocumentStore:
    """Keep revisions attached to their trace within the caller's transaction."""

    def __init__(self, connection: "DuckDBPyConnection"):
        self._db = connection
        self._db.execute("CREATE SEQUENCE IF NOT EXISTS document_publication_order")
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS document_revisions (
                deployment_key VARCHAR NOT NULL,
                trace_id VARCHAR NOT NULL,
                kind VARCHAR NOT NULL,
                identity_kind VARCHAR NOT NULL,
                identity VARCHAR NOT NULL,
                payload_digest VARCHAR NOT NULL,
                payload JSON NOT NULL,
                publication_order BIGINT NOT NULL DEFAULT nextval('document_publication_order'),
                PRIMARY KEY (deployment_key, trace_id, kind, identity_kind, identity)
            )
        """)

    def append(
        self, trace: TraceKey, kind: DocumentKind, payload: object, *, revision_id: str | None = None,
    ) -> DocumentWrite:
        # No explicit revision ID means an exact earlier payload is a retry,
        # even if it is no longer the active report.
        serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = sha256(serialized.encode()).hexdigest()
        target = [trace.deployment_key, trace.trace_id, kind]
        if revision_id is None:
            duplicate = self._db.execute("""
                SELECT 1 FROM document_revisions
                WHERE deployment_key = ? AND trace_id = ? AND kind = ? AND payload_digest = ?
                LIMIT 1
            """, [*target, digest]).fetchone()
            if duplicate:
                return "duplicate"
            identity_kind, identity = "content", digest
        else:
            previous = self._db.execute("""
                SELECT payload_digest FROM document_revisions
                WHERE deployment_key = ? AND trace_id = ? AND kind = ?
                      AND identity_kind = 'revision' AND identity = ?
            """, [*target, revision_id]).fetchone()
            if previous is not None:
                return "duplicate" if previous[0] == digest else "conflict"
            identity_kind, identity = "revision", revision_id

        self._db.execute("""
            INSERT INTO document_revisions (
                deployment_key, trace_id, kind, identity_kind, identity, payload_digest, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [*target, identity_kind, identity, digest, serialized])
        return "accepted"

    def current(self, trace: TraceKey, kind: DocumentKind) -> DocumentRevision | None:
        return self.current_from(self._db, trace, kind)

    @staticmethod
    def current_from(db, trace: TraceKey, kind: DocumentKind) -> DocumentRevision | None:
        row = db.execute("""
            SELECT payload FROM document_revisions
            WHERE deployment_key = ? AND trace_id = ? AND kind = ?
            ORDER BY publication_order DESC LIMIT 1
        """, [trace.deployment_key, trace.trace_id, kind]).fetchone()
        return DocumentRevision(json.loads(row[0])) if row is not None else None
