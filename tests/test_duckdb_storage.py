"""The first one-file slice: trace identity and typed spans share a transaction."""

import pytest

from finchvox.analysis_records import build_analysis_records
from finchvox.call_catalog import CallMatchConflict, TraceKey
from finchvox.duckdb_catalog import DuckDBCallCatalog
from finchvox.duckdb_documents import DocumentRevision, DuckDBDocumentStore
from finchvox.duckdb_spans import DuckDBSpanStore, SpanAppendResult, StoredSpan

duckdb = pytest.importorskip("duckdb")

DEPLOYMENT = "test"
TRACE = TraceKey(DEPLOYMENT, "1" * 32)
RELATED = TraceKey(DEPLOYMENT, "2" * 32)
OTHER = TraceKey(DEPLOYMENT, "3" * 32)
STAMP = 1796893200123456789


def test_call_links_and_raw_spans_share_one_duckdb_commit(tmp_path):
    path = tmp_path / "evidence.duckdb"
    root = StoredSpan({
        "trace_id_hex": TRACE.trace_id, "span_id_hex": "f" * 16,
        "name": "agent_session", "start_time_unix_nano": str(STAMP),
        "end_time_unix_nano": str(STAMP),
        "attributes": [{"key": "example", "value": {"array_value": {"values": [
            {"int_value": "9007199254740993"}, {"bool_value": False},
        ]}}}],
    })
    later = StoredSpan({
        "trace_id_hex": TRACE.trace_id, "span_id_hex": "a" * 16,
        "name": "agent_turn", "start_time_unix_nano": str(STAMP + 1),
        "end_time_unix_nano": str(STAMP + 1),
    })
    missing = StoredSpan({"name": "function_tool"}, archive_key="trace.jsonl:3")
    invalid = StoredSpan({"name": "function_tool"})
    conflicting = StoredSpan({**root.payload, "start_time_unix_nano": str(STAMP + 31 * 86_400_000_000_000)})

    with duckdb.connect(path) as connection:
        catalog = DuckDBCallCatalog(connection)
        spans = DuckDBSpanStore(connection)
        with connection.cursor() as reader:
            read_catalog = DuckDBCallCatalog(reader)
            read_spans = DuckDBSpanStore(reader)
            connection.begin()
            catalog.register_conversation(TRACE, job_id="AJ_order", session_id="before-cutover")
            spans.append(TRACE, [root, later])
            assert read_catalog.replay_trace(DEPLOYMENT, "before-cutover") is None
            assert read_spans.read(TRACE) == []
            connection.rollback()

            connection.begin()
            link = catalog.register_conversation(TRACE, job_id="AJ_order", session_id="before-cutover")
            assert spans.append(TRACE, [later, root, conflicting, missing, invalid]) == SpanAppendResult(3, 0, 1, 1)
            reader.begin()
            assert read_catalog.replay_trace(DEPLOYMENT, "before-cutover") is None
            connection.commit()
            assert read_spans.read(TRACE) == []
            reader.commit()
            assert read_catalog.replay_trace(DEPLOYMENT, "before-cutover") == TRACE
            assert read_spans.read(TRACE) == [root, later, missing]

    with duckdb.connect(path) as restarted:
        catalog = DuckDBCallCatalog(restarted)
        spans = DuckDBSpanStore(restarted)
        assert catalog.register_conversation(TRACE, job_id="AJ_order") == link
        assert spans.append(TRACE, [root, later, missing]) == SpanAppendResult(0, 3, 0, 0)
        assert spans.append(TRACE, [conflicting]) == SpanAppendResult(0, 0, 1, 0)
        recovered = [span.payload for span in spans.read(TRACE)]
        records = build_analysis_records(link.session_id, recovered, None)
        assert [row.start_time for row in records.spans] == [STAMP, STAMP + 1]
        assert [row.duration_ms for row in records.spans] == [0, 0]
        assert records.session.session_id == "before-cutover"
        assert recovered[0]["attributes"] == root.payload["attributes"]


def test_duckdb_reopen_preserves_membership_aliases_and_ambiguous_jobs(tmp_path):
    path = tmp_path / "evidence.duckdb"
    with duckdb.connect(path) as connection:
        catalog = DuckDBCallCatalog(connection)
        first = catalog.register_conversation(TRACE, job_id="AJ_order", session_id="saved-before-cutover")
        linked = catalog.link_related_trace(RELATED, job_id="AJ_order")
        with pytest.raises(CallMatchConflict):
            catalog.register_conversation(OTHER, job_id="AJ_order")

    with duckdb.connect(path) as reopened:
        catalog = DuckDBCallCatalog(reopened)
        assert catalog.call_traces(DEPLOYMENT, first.call_id) == {TRACE, RELATED}
        assert catalog.replay_trace(DEPLOYMENT, first.session_id) == TRACE
        assert catalog.replay_trace(DEPLOYMENT, linked.session_id) == RELATED
        assert catalog.link_related_trace(OTHER, job_id="AJ_order") is None


def test_duckdb_report_and_environment_retries_keep_the_latest_revision_after_reopen(tmp_path):
    path = tmp_path / "evidence.duckdb"
    old = {"chat_history": {"items": [{"type": "message", "role": "assistant", "content": ["First"]}]}}
    latest = {"chat_history": {"items": [{"type": "message", "role": "assistant", "content": ["New"]}]}}
    with duckdb.connect(path) as connection:
        documents = DuckDBDocumentStore(connection)
        assert documents.append(TRACE, "report", old) == "accepted"
        assert documents.append(TRACE, "report", latest) == "accepted"
        assert documents.append(TRACE, "environment", old) == "accepted"
        assert documents.append(TRACE, "environment", {"version": "1.9.1"}) == "accepted"

        connection.begin()
        documents.append(TRACE, "report", {"chat_history": "interrupted update"})
        connection.rollback()

    with duckdb.connect(path) as reopened:
        documents = DuckDBDocumentStore(reopened)
        assert documents.append(TRACE, "report", old) == "duplicate"
        assert documents.append(TRACE, "environment", old) == "duplicate"
        assert documents.current(TRACE, "report") == DocumentRevision(latest)
        assert documents.current(TRACE, "environment") == DocumentRevision({"version": "1.9.1"})
        assert documents.append(RELATED, "report", old) == "accepted"
        assert documents.append(TRACE, "report", old, revision_id="operator-restore") == "accepted"
        assert documents.append(TRACE, "report", old, revision_id="operator-restore") == "duplicate"
        assert documents.append(TRACE, "report", latest, revision_id="operator-restore") == "conflict"
        assert documents.current(TRACE, "report") == DocumentRevision(old)
        assert documents.current(RELATED, "environment") is None
        assert documents.append(RELATED, "environment", None) == "accepted"
        assert documents.current(RELATED, "environment") == DocumentRevision(None)
