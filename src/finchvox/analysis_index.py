"""Rebuildable local index of the timing evidence in saved session files."""

import json
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import astuple
from pathlib import Path
from threading import Event, Lock, Thread
from uuid import uuid4

from loguru import logger
from starlette.concurrency import run_in_threadpool

from finchvox.analysis_records import AnalysisRecords, build_analysis_records
from finchvox.collector.config import get_sessions_base_dir
from finchvox.session import SAFE_SESSION_ID, Session
from finchvox.session_lock import session_write_lock

INDEX_FILENAME = "analysis-index.sqlite3"
INDEX_VERSION = 3
RECONCILE_SECONDS = 15
WRITE_COALESCE_SECONDS = 0.15
_MALFORMED_DATA = (ValueError, TypeError, AttributeError, RecursionError, OverflowError, KeyError)

_SCHEMA = """
CREATE TABLE index_state (revision TEXT NOT NULL, reconciled_at INTEGER);
CREATE TABLE sources (
    session_id TEXT PRIMARY KEY, fingerprint TEXT, status TEXT NOT NULL
);
CREATE INDEX sources_status ON sources(status);
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY REFERENCES sources ON DELETE CASCADE,
    start_time INTEGER, duration_ms REAL, service_name TEXT, service_version TEXT,
    deployment_id TEXT, agent_turn_count INTEGER NOT NULL, measured_reply_count INTEGER NOT NULL,
    reply_timing_source TEXT, max_reply_latency_ms REAL, max_reply_span_id TEXT,
    tool_error_count INTEGER NOT NULL
);
CREATE TABLE replies (
    session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE,
    reply_index INTEGER NOT NULL, measured_at INTEGER, reply_latency_ms REAL NOT NULL,
    source TEXT NOT NULL, span_id TEXT,
    service_name TEXT, service_version TEXT, deployment_id TEXT,
    PRIMARY KEY (session_id, reply_index)
);
CREATE TABLE spans (
    session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE,
    span_id TEXT NOT NULL, parent_span_id TEXT, name TEXT NOT NULL, category TEXT NOT NULL,
    start_time INTEGER, relative_time_ms REAL, duration_ms REAL, first_output_ms REAL,
    is_error INTEGER NOT NULL, hidden INTEGER NOT NULL, tool_name TEXT,
    service_name TEXT, service_version TEXT, deployment_id TEXT, turn_timings TEXT,
    PRIMARY KEY (session_id, span_id)
);
CREATE INDEX sessions_by_start ON sessions(start_time, session_id);
CREATE INDEX replies_by_time ON replies(measured_at, session_id, reply_index);
CREATE INDEX spans_by_start ON spans(start_time, session_id, span_id);
CREATE INDEX trace_by_start ON spans(session_id, start_time, span_id);
CREATE INDEX spans_by_parent ON spans(session_id, parent_span_id);
"""


class AnalysisUnavailable(Exception):
    """The analysis index has not caught up after startup or needs recovery."""


class IndexChanged(Exception):
    """The archive changed before a consistent read could be made."""


class _RebuildIndex(Exception):
    pass


def _is_corrupt(error: sqlite3.DatabaseError) -> bool:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _file_signature(path: Path) -> str | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


def _fingerprint(session: Session) -> str | None:
    if session.session_dir.is_symlink() or session.session_dir.is_junction():
        return None
    trace = _file_signature(session.trace_file)
    if trace is None:
        return None
    report = _file_signature(session.session_dir / "livekit_report.json")
    return f"{trace}/{report or ''}"


def _parse_spans(data: bytes) -> list[dict]:
    spans = [json.loads(line) for line in data.splitlines() if line.strip()]
    if any(not isinstance(span, dict) for span in spans):
        raise ValueError("Expected a JSON object for each span")
    return spans


class AnalysisIndex:
    def __init__(self, data_dir: Path):
        self.path = data_dir / INDEX_FILENAME
        self.sessions_dir = get_sessions_base_dir(data_dir)
        self._ready = Event()
        self._rebuild = Event()
        self._wake = Event()
        self._stop = Event()
        self._pending_lock = Lock()
        self._pending: set[str] = set()
        self._worker: Thread | None = None

    def notify_session_changed(self, session_id: str) -> None:
        """Queue a refresh without reading files or touching SQLite."""
        if SAFE_SESSION_ID.fullmatch(session_id):
            with self._pending_lock:
                self._pending.add(session_id)
            self._wake.set()

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        if self._worker is not None:
            raise RuntimeError("The analysis index worker is already running")
        self._stop.clear()
        worker = Thread(target=self._run, name="finchvox-analysis-index", daemon=True)
        self._worker = worker
        worker.start()
        try:
            yield
        finally:
            self._stop.set()
            self._ready.clear()
            self._wake.set()
            await run_in_threadpool(worker.join)
            self._worker = None

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Keep the revision, count and page in one SQLite read transaction."""
        if not self.ready:
            raise AnalysisUnavailable
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                yield db
        except sqlite3.DatabaseError as error:
            if _is_corrupt(error):
                self._ready.clear()
                self._rebuild.set()
                self._wake.set()
            logger.exception("Could not read the Finchvox analysis index")
            raise AnalysisUnavailable from error

    def _open(self, db: sqlite3.Connection) -> None:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if version == 0 and not tables:
            db.executescript(f"BEGIN; {_SCHEMA} PRAGMA user_version = {INDEX_VERSION}; COMMIT;")
        elif (
            version != INDEX_VERSION
            or not {"index_state", "sources", "sessions", "replies", "spans"} <= tables
            or db.execute("PRAGMA quick_check").fetchone() != ("ok",)
        ):
            raise _RebuildIndex
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        # A power loss may roll back recent index transactions. The archive
        # stays authoritative and startup reconciles any missing updates.
        db.execute("PRAGMA synchronous = NORMAL")
        with db:
            db.execute("DELETE FROM index_state")
            db.execute("INSERT INTO index_state(revision) VALUES(?)", (uuid4().hex,))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.path)) as db:
                    self._open(db)
                    self._refresh_loop(db)
            except _RebuildIndex:
                self._ready.clear()
                self._discard()
            except sqlite3.DatabaseError as error:
                self._ready.clear()
                logger.exception("Finchvox analysis indexing failed; scheduling a retry")
                if _is_corrupt(error):
                    self._discard()
                else:
                    self._stop.wait(RECONCILE_SECONDS)
            except OSError:
                self._ready.clear()
                logger.exception("Finchvox analysis could not access the archive or index")
                self._stop.wait(RECONCILE_SECONDS)
        self._ready.clear()

    def _discard(self) -> None:
        logger.warning("Rebuilding the Finchvox analysis index from saved sessions")
        try:
            for suffix in ("-wal", "-shm", "-journal", ""):
                self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not discard the Finchvox analysis index; scheduling a retry")
            self._stop.wait(RECONCILE_SECONDS)

    def _archive_ids(self) -> set[str]:
        try:
            return {
                path.name for path in self.sessions_dir.iterdir()
                if SAFE_SESSION_ID.fullmatch(path.name) and path.is_dir()
            }
        except FileNotFoundError:
            return set()

    def _archive_alias(self, session_id: str, archive_ids: set[str]) -> str | None:
        # A notification can use another spelling of the same directory on a
        # case-insensitive filesystem. Never fold distinct directories together.
        incoming = self.sessions_dir / session_id
        for actual in archive_ids:
            if actual.casefold() == session_id.casefold():
                try:
                    if incoming.samefile(self.sessions_dir / actual):
                        return actual
                except FileNotFoundError:
                    continue
        return None

    def _refresh_loop(self, db: sqlite3.Connection) -> None:
        next_scan = 0
        archive_ids: set[str] = set()
        while not self._stop.is_set():
            self._wake.clear()
            if self._rebuild.is_set():
                self._rebuild.clear()
                raise _RebuildIndex
            with self._pending_lock:
                pending, self._pending = self._pending, set()
            scan = not self.ready or time.monotonic() >= next_scan
            if scan or pending - archive_ids:
                current_ids = self._archive_ids()
                pending.update(archive_ids - current_ids)
                archive_ids = current_ids
            if scan:
                pending.update(archive_ids)
                pending.update(row[0] for row in db.execute("SELECT session_id FROM sources"))
            missing = pending - archive_ids
            refresh = pending & archive_ids
            for session_id in missing:
                if db.execute("SELECT 1 FROM sources WHERE session_id = ?", (session_id,)).fetchone():
                    self._publish(db, session_id, None, None, None)
                if alias := self._archive_alias(session_id, archive_ids):
                    refresh.add(alias)
            for session_id in sorted(refresh):
                if self._stop.is_set():
                    return
                self._refresh(db, session_id)
            if self._stop.is_set():
                return
            if scan:
                with db:
                    db.execute("UPDATE index_state SET reconciled_at = ?", (time.time_ns(),))
                self._ready.set()
                next_scan = time.monotonic() + RECONCILE_SECONDS
            if self._wake.wait(max(0, next_scan - time.monotonic())):
                self._stop.wait(WRITE_COALESCE_SECONDS)

    def _refresh(self, db: sqlite3.Connection, session_id: str) -> None:
        previous = db.execute(
            "SELECT fingerprint FROM sources WHERE session_id = ?", (session_id,),
        ).fetchone()
        session = Session(self.sessions_dir / session_id, load_metadata=False)
        fingerprint, records, status = None, None, "unreadable"
        try:
            with session_write_lock(session.session_dir):
                fingerprint = _fingerprint(session)
                if fingerprint is not None:
                    if previous == (fingerprint,):
                        return
                    trace = session.trace_file.read_bytes()
                    report_file = session.session_dir / "livekit_report.json"
                    try:
                        raw_report = report_file.read_bytes()
                    except FileNotFoundError:
                        raw_report = None
            if fingerprint is None:
                if previous is not None:
                    self._publish(db, session_id, None, None, None)
                return
            spans = _parse_spans(trace)
            if raw_report is None:
                records = build_analysis_records(session_id, spans, None)
                status = "indexed" if records is not None else "unsupported"
            else:
                try:
                    report = json.loads(raw_report)
                    if not isinstance(report, dict):
                        raise TypeError("Expected a JSON SessionReport object")
                    records = build_analysis_records(session_id, spans, report)
                    status = "indexed" if records is not None else "unsupported"
                except _MALFORMED_DATA:
                    # Keep usable spans even if the separate report is damaged.
                    records = build_analysis_records(session_id, spans, None)
                    status = "unreadable_report" if records is not None else "unsupported"
                    logger.exception(f"Could not index the report for saved session {session_id}")
        except FileNotFoundError:
            # An external edit can remove the trace between stat and read.
            self._publish(db, session_id, None, None, None)
            return
        except _MALFORMED_DATA:
            logger.exception(f"Could not index saved session {session_id}")
        self._publish(db, session_id, fingerprint, records, status)

    def _publish(
        self, db: sqlite3.Connection, session_id: str, fingerprint: str | None,
        records: AnalysisRecords | None, status: str | None,
    ) -> None:
        if self._stop.is_set():
            return
        with db:
            db.execute("DELETE FROM sources WHERE session_id = ?", (session_id,))
            if status is not None:
                db.execute("INSERT INTO sources VALUES (?, ?, ?)", (session_id, fingerprint, status))
            if records is not None:
                db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           astuple(records.session))
                db.executemany("INSERT INTO replies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               ((session_id, *astuple(row)) for row in records.replies))
                db.executemany("INSERT INTO spans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               ((session_id, *astuple(row)) for row in records.spans))
            db.execute("UPDATE index_state SET revision = ?", (uuid4().hex,))
            if self._stop.is_set():
                db.rollback()
