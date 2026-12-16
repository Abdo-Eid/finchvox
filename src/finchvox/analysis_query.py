"""Saved-session query semantics shared by SQL readers."""

import hashlib
import json
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from math import isfinite
from typing import Protocol
from urllib.parse import quote

from finchvox.analysis_types import (
    MAX_PAGE_SIZE,
    MAX_WINDOW_DAYS,
    AnalysisUnavailable,
    Catalog,
    Comparison,
    DatasetName,
    IndexChanged,
    QueryRequest,
    QueryResult,
    SpanDetail,
    SpanPage,
    format_timestamp,
    parse_timestamp,
)
from finchvox.trace_fields import MAX_TIMESTAMP

MAX_TURN_STEPS = 50
_COMPARISONS = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_NULL_OPERATORS = {"is_null": "IS NULL", "not_null": "IS NOT NULL"}


class AnalysisSource(Protocol):
    def read(self) -> AbstractContextManager: ...


def _named_rows(cursor) -> list[dict]:
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


@dataclass(frozen=True)
class AnalysisField:
    type: str
    description: str
    unit: str | None = None
    nullable: bool = False
    sortable: bool = False
    groupable: bool = False

    @property
    def operators(self) -> list[str]:
        if self.type == "url":
            return []
        operators = ["eq", "ne"]
        if self.type in ("integer", "number", "timestamp"):
            operators.extend(("gt", "gte", "lt", "lte"))
        if self.nullable:
            operators.extend(_NULL_OPERATORS)
        return operators


@dataclass(frozen=True)
class Dataset:
    row_unit: str
    window_field: str
    ids: tuple[str, ...]
    fields: dict[str, AnalysisField]


_SESSION_ID = AnalysisField("string", "Saved Finchvox replay ID; one trace archive, not a call ID.")
_SPAN_ID = AnalysisField("string", "Saved OpenTelemetry span ID within the session.")
_TRACE_URL = AnalysisField("url", "Relative URL that opens the exact cited span in Finchvox.")


def _labels(scope: str) -> dict[str, AnalysisField]:
    return {
        "service_name": AnalysisField(
            "string", f"OpenTelemetry service.name {scope}.", nullable=True, groupable=True,
        ),
        "service_version": AnalysisField(
            "string", f"OpenTelemetry service.version {scope}.", nullable=True, groupable=True,
        ),
        "deployment_id": AnalysisField(
            "string", f"LiveKit lk.deployment_id {scope}.", nullable=True, groupable=True,
        ),
    }


_DATASETS = {
    "sessions": Dataset("saved trace archive", "start_time", ("session_id",), {
        "session_id": _SESSION_ID,
        "start_time": AnalysisField(
            "timestamp", "Earliest recorded span start.", "UTC", nullable=True, sortable=True,
        ),
        **_labels("on the agent_session span, or from unambiguous labels for a service in a partial trace"),
        "duration_ms": AnalysisField(
            "number", "Elapsed time from the earliest span start to latest span end.",
            "ms", nullable=True, sortable=True,
        ),
        "agent_turn_count": AnalysisField("integer", "Number of recorded agent_turn spans."),
        "measured_reply_count": AnalysisField(
            "integer",
            "Number of valid end-to-end reply measurements recorded by LiveKit, including a reply cut off "
            "after it started playing. Zero means none observed. Estimates are not counted.",
            sortable=True,
        ),
        "reply_timing_source": AnalysisField(
            "string", "span, livekit_session_report, or null if no reply timing was recorded.",
            nullable=True, groupable=True,
        ),
        "max_reply_latency_ms": AnalysisField(
            "number",
            "Maximum measured end-to-end reply latency. Null means not measured. "
            "Estimates are excluded; see max_estimated_reply_latency_ms.",
            "ms", nullable=True, sortable=True,
        ),
        "max_reply_span_id": AnalysisField(
            "string", "Saved reply span for the maximum measurement, when linked.", nullable=True,
        ),
        "tool_error_count": AnalysisField(
            "integer", "Count of recorded tool spans flagged as errors; not a call outcome.",
            sortable=True,
        ),
        "heard_reply_count": AnalysisField(
            "integer",
            "Agent replies the caller heard in full after first speaking, from LiveKit turn spans. "
            "Null without turn spans.",
            nullable=True,
        ),
        "timed_reply_count": AnalysisField(
            "integer",
            "How many of heard_reply_count carry LiveKit's timing on their turn span. LiveKit does not time "
            "a reply that restarted because the caller kept talking. Null without turn spans; when "
            "reply_timing_source is livekit_session_report, timings came from the report instead.",
            nullable=True,
        ),
        "estimated_reply_count": AnalysisField(
            "integer", "Replies LiveKit did not time that have an estimate.", sortable=True,
        ),
        "max_estimated_reply_latency_ms": AnalysisField(
            "number",
            "Largest estimate for a reply LiveKit did not time: agent speech start minus the caller's last "
            "speech stop since the previous reply, both from the session report. Not a measurement. "
            "Null means no estimate.",
            "ms", nullable=True, sortable=True,
        ),
        "max_estimated_reply_span_id": AnalysisField(
            "string", "Saved reply span for the largest estimate, when linked.", nullable=True,
        ),
        "session_url": AnalysisField("url", "Relative URL for opening the session in Finchvox."),
        "max_reply_trace_url": AnalysisField("url", _TRACE_URL.description, nullable=True),
        "max_estimated_reply_trace_url": AnalysisField("url", _TRACE_URL.description, nullable=True),
    }),
    "replies": Dataset(
        "end-to-end reply timing: a LiveKit measurement or an estimate", "measured_at",
        ("session_id", "reply_index"), {
        "session_id": _SESSION_ID,
        "reply_index": AnalysisField("integer", "Zero-based position in time order in this index revision."),
        "measured_at": AnalysisField(
            "timestamp", "Reply span start, or report message creation time for other sources.",
            "UTC", nullable=True, sortable=True,
        ),
        "reply_latency_ms": AnalysisField(
            "number", "LiveKit end-to-end reply timing, or an estimate by source; not measured from audio.",
            "ms", sortable=True,
        ),
        "source": AnalysisField(
            "string",
            "span or livekit_session_report for a LiveKit measurement; estimate for a reply LiveKit did "
            "not time, estimated from the report's speech times. Filter source ne estimate for measurements.",
            groupable=True,
        ),
        "span_id": AnalysisField(
            "string", "The saved reply span if directly recorded or unambiguously matched.",
            nullable=True,
        ),
        **_labels("on the span that recorded the measurement (null for report measurements and estimates)"),
        "trace_url": AnalysisField("url", _TRACE_URL.description, nullable=True),
    }),
    "spans": Dataset("saved span", "start_time", ("session_id", "span_id"), {
        "session_id": _SESSION_ID,
        "span_id": _SPAN_ID,
        "parent_span_id": AnalysisField("string", "Recorded parent span ID, if supplied.", nullable=True),
        "name": AnalysisField("string", "Original span name, such as llm_request or function_tool."),
        "category": AnalysisField(
            "string", "Finchvox category, such as llm, tts, or tool.", groupable=True,
        ),
        "start_time": AnalysisField("timestamp", "Recorded span start.", "UTC", nullable=True, sortable=True),
        "relative_time_ms": AnalysisField("number", "Time since the first saved span.", "ms", nullable=True),
        "duration_ms": AnalysisField("number", "Recorded span duration.", "ms", nullable=True, sortable=True),
        "first_output_ms": AnalysisField(
            "number", "Recorded wait for first LLM or TTS output, when available.",
            "ms", nullable=True, sortable=True,
        ),
        "is_error": AnalysisField("boolean", "True if the saved span is marked as an error.", groupable=True),
        "hidden": AnalysisField("boolean", "Hidden in replay by default (usually a wrapper)."),
        "tool_name": AnalysisField("string", "Recorded function name, if supplied.", nullable=True),
        **_labels("on this span"),
        "trace_url": _TRACE_URL,
    }),
}

_EXAMPLES = {
    "reply_overview": {
        "dataset": "sessions", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "sort": {"field": "max_reply_latency_ms", "direction": "desc"}, "limit": MAX_PAGE_SIZE,
    },
    "slow_sessions": {
        "dataset": "sessions", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "filters": [{"field": "max_reply_latency_ms", "op": "gt", "value": 3000}],
    },
    "slow_untimed_replies": {
        "dataset": "sessions", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "filters": [{"field": "max_estimated_reply_latency_ms", "op": "gt", "value": 3000}],
    },
    "reply_timing_coverage": {
        "dataset": "sessions", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "mode": "count", "group_by": ["reply_timing_source"],
    },
    "tool_errors": {
        "dataset": "spans", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "filters": [{"field": "category", "op": "eq", "value": "tool"},
                    {"field": "is_error", "op": "eq", "value": True}],
    },
    "tool_context": {
        "dataset": "spans", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "sort": {"field": "start_time", "direction": "asc"}, "limit": MAX_PAGE_SIZE,
    },
    "measured_replies_by_service": {
        "dataset": "replies", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
        "mode": "count", "group_by": ["service_name", "service_version"],
        "filters": [{"field": "source", "op": "ne", "value": "estimate"}],
    },
}


def _index_status(db) -> dict:
    state = db.execute("SELECT revision, reconciled_at FROM index_state").fetchone()
    [coverage] = _named_rows(db.execute("""
        SELECT
            (SELECT count(*) FROM sessions WHERE start_time IS NULL) AS sessions_without_start_time,
            (SELECT count(*) FROM replies WHERE measured_at IS NULL) AS replies_without_measured_at,
            (SELECT count(*) FROM spans WHERE start_time IS NULL) AS spans_without_start_time
    """))
    return {
        "ready": True,
        "revision": state[0],
        "reconciled_at": format_timestamp(state[1]),
        **dict(coverage),
    }


def catalog(index: AnalysisSource) -> Catalog:
    try:
        with index.read() as db:
            status = _index_status(db)
    except AnalysisUnavailable:
        status = {"ready": False}
    return {
        "version": 1,
        "platform": "livekit",
        "index": status,
        "limits": {"page_size": MAX_PAGE_SIZE, "window_days": MAX_WINDOW_DAYS},
        "datasets": {
            name: {
                "row_unit": dataset.row_unit,
                "window_field": dataset.window_field,
                "fields": {
                    key: {**asdict(field), "operators": field.operators}
                    for key, field in dataset.fields.items()
                },
            }
            for name, dataset in _DATASETS.items()
        },
        "examples": _EXAMPLES,
        "workflows": {
            "reply_overview": (
                "On a complete page (no next_cursor), count measured sessions by measured_reply_count > 0, "
                "missing sessions by measured_reply_count == 0, and slow sessions by maximum latency. "
                "Read the slowest cited turn's span detail: it includes its model and speech steps, "
                "first-output timings, and replay links. LiveKit does not time a reply that restarted because "
                "the caller kept talking, often the slowest: compare timed_reply_count with heard_reply_count, "
                "and report max_estimated_reply_latency_ms separately as an estimate. For larger windows use "
                "slow_sessions, slow_untimed_replies and reply_timing_coverage."
            ),
            "tool_context": (
                "For a small window, one complete span page contains the failed tool rows, later attempts, "
                "and their parents. Follow parent_span_id within each session to determine turn ancestry. "
                "Cite trace_url directly; read more only if the rows needed are missing. A later unflagged "
                "attempt can suggest a retry but does not establish a business outcome."
            ),
        },
    }


def _filter_value(spec: AnalysisField, comparison: Comparison):
    value = comparison.value
    if comparison.op in _NULL_OPERATORS:
        if value is not None:
            raise ValueError(f"{comparison.op} does not take a value")
        return None
    if spec.type in ("timestamp", "string") and isinstance(value, str) and len(value) <= 1024:
        return parse_timestamp(value) if spec.type == "timestamp" else value
    if spec.type == "boolean" and isinstance(value, bool):
        return int(value)
    if type(value) is int and spec.type in ("integer", "number") and abs(value) <= MAX_TIMESTAMP:
        return value
    if type(value) is float and spec.type == "number" and isfinite(value):
        return value
    raise ValueError(f"{comparison.field} requires a {spec.type} value")


def _offset(cursor: str | None, key: str, status: dict) -> int:
    if cursor is None:
        return 0
    query_key, revision, offset = cursor.split(".")
    if query_key != key:
        raise ValueError("Cursor belongs to a different query")
    if revision != status["revision"]:
        raise IndexChanged
    return int(offset)


def _next_cursor(offset: int, count: int, key: str, status: dict) -> str | None:
    return f"{key}.{status['revision']}.{offset}" if offset < count else None


def _session_url(session_id: str) -> str:
    return f"/sessions/{quote(session_id, safe='')}"


def _span_trace_url(session_id: str, span_id: str) -> str:
    return f"{_session_url(session_id)}#trace?span={quote(span_id, safe='')}"


def _row(dataset: DatasetName, record: dict) -> dict:
    row = dict(record)
    for field, spec in _DATASETS[dataset].fields.items():
        if spec.type == "timestamp":
            row[field] = format_timestamp(row[field])
        if spec.type == "boolean":
            row[field] = bool(row[field])
    session_id = row["session_id"]
    if dataset == "sessions":
        row["session_url"] = _session_url(session_id)
        for prefix in ("max_reply", "max_estimated_reply"):
            span_id = row[f"{prefix}_span_id"]
            row[f"{prefix}_trace_url"] = _span_trace_url(session_id, span_id) if span_id else None
    else:
        row["trace_url"] = _span_trace_url(session_id, row["span_id"]) if row["span_id"] else None
    return row


def _projection(dataset: DatasetName) -> str:
    return ", ".join(
        f"d.{key}" for key, field in _DATASETS[dataset].fields.items() if field.type != "url"
    )


def query(index: AnalysisSource, request: QueryRequest, *, scope: str = "") -> QueryResult:
    """Use only validated catalog fields in SQL and bind all client values."""
    dataset = _DATASETS[request.dataset]
    time_column = f"d.{dataset.window_field}"
    clauses = [f"{time_column} >= ?", f"{time_column} < ?"]
    parameters = [parse_timestamp(request.from_time), parse_timestamp(request.to_time)]
    for comparison in request.filters:
        field = dataset.fields.get(comparison.field)
        if field is None or comparison.op not in field.operators:
            raise ValueError(f"Unsupported filter: {comparison.field} {comparison.op}")
        column = f"d.{comparison.field}"
        value = _filter_value(field, comparison)
        if comparison.op in _NULL_OPERATORS:
            clauses.append(f"{column} {_NULL_OPERATORS[comparison.op]}")
        else:
            clauses.append(f"{column} {_COMPARISONS[comparison.op]} ?")
            parameters.append(value)
    for field in request.group_by:
        if field not in dataset.fields or not dataset.fields[field].groupable:
            raise ValueError(f"Cannot group by {field}")
    sort_field = request.sort.field if request.sort else dataset.window_field
    if sort_field not in dataset.fields or not dataset.fields[sort_field].sortable:
        raise ValueError(f"Cannot sort by {sort_field}")

    source = f"{request.dataset} AS d WHERE {' AND '.join(clauses)}"
    key = hashlib.sha256((scope + request.model_dump_json(exclude={"cursor"})).encode()).hexdigest()[:32]
    with index.read() as db:
        status = _index_status(db)
        offset = _offset(request.cursor, key, status)
        total = db.execute(f"SELECT count(*) FROM {source}", parameters).fetchone()[0]
        result = {"dataset": request.dataset, "row_unit": dataset.row_unit, "total_count": total,
                  "index": status, "next_cursor": None}
        if request.mode == "rows":
            column = f"d.{sort_field}"
            direction = request.sort.direction if request.sort else "desc"
            tie_break = ", ".join(f"d.{field}" for field in dataset.ids)
            rows = db.execute(
                f"SELECT {_projection(request.dataset)} FROM {source} "
                f"ORDER BY {column} {direction} NULLS LAST, {tie_break} LIMIT ? OFFSET ?",
                (*parameters, request.limit, offset),
            )
            result["rows"] = [_row(request.dataset, row) for row in _named_rows(rows)]
            result["next_cursor"] = _next_cursor(offset + request.limit, total, key, status)
        elif request.group_by:
            columns = ", ".join(f"d.{field}" for field in request.group_by)
            grouped = f"FROM {source} GROUP BY {columns}"
            group_count = db.execute(f"SELECT count(*) FROM (SELECT 1 {grouped})", parameters).fetchone()[0]
            rows = db.execute(
                f"SELECT {columns}, count(*) AS count {grouped} "
                f"ORDER BY {', '.join(f'd.{field} NULLS FIRST' for field in request.group_by)} LIMIT ? OFFSET ?",
                (*parameters, request.limit, offset),
            )
            result["groups"] = [
                {"values": {field: bool(row[field]) if dataset.fields[field].type == "boolean"
                            else row[field] for field in request.group_by}, "count": row["count"]}
                for row in _named_rows(rows)
            ]
            result["next_cursor"] = _next_cursor(offset + request.limit, group_count, key, status)
        return result


def list_spans(
    index: AnalysisSource, session_id: str, limit: int, cursor: str | None, *, scope: str = "",
) -> SpanPage | None:
    key = hashlib.sha256(f"{scope}spans/{session_id}/{limit}".encode()).hexdigest()[:32]
    with index.read() as db:
        status = _index_status(db)
        offset = _offset(cursor, key, status)
        if not db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone():
            return None
        total = db.execute("SELECT count(*) FROM spans WHERE session_id = ?", (session_id,)).fetchone()[0]
        rows = db.execute(
            f"SELECT {_projection('spans')} FROM spans AS d WHERE d.session_id = ? "
            "ORDER BY d.start_time NULLS LAST, d.span_id LIMIT ? OFFSET ?",
            (session_id, limit, offset),
        )
        return {
            "session_id": session_id,
            "spans": [_row("spans", row) for row in _named_rows(rows)],
            "total_count": total,
            "next_cursor": _next_cursor(offset + limit, total, key, status),
            "index": status,
        }


def _turn_evidence(db, session_id: str, span_id: str, timings: str) -> dict:
    # UNION deduplicates span IDs, so a damaged parent cycle cannot repeat a step
    # or loop forever. Hidden wrappers are followed but omitted from the result.
    rows = _named_rows(db.execute(f"""
        WITH RECURSIVE descendants(span_id) AS (
            SELECT CAST(? AS VARCHAR)
            UNION
            SELECT d.span_id FROM spans AS d JOIN descendants ON d.parent_span_id = descendants.span_id
            WHERE d.session_id = ?
        )
        SELECT {_projection('spans')}, count(*) OVER () AS step_count
        FROM descendants JOIN spans AS d USING (span_id)
        WHERE d.session_id = ? AND d.span_id != ? AND NOT d.hidden
            AND d.category IN ('llm', 'tts', 'tool')
        ORDER BY d.start_time NULLS LAST, d.span_id LIMIT ?
    """, (span_id, session_id, session_id, span_id, MAX_TURN_STEPS)))
    steps = [_row("spans", row) for row in rows]
    for step in steps:
        del step["step_count"]
    return {
        "timings": json.loads(timings),
        "step_count": rows[0]["step_count"] if rows else 0,
        "steps": steps,
    }


def get_span(index: AnalysisSource, session_id: str, span_id: str) -> SpanDetail | None:
    with index.read() as db:
        status = _index_status(db)
        rows = _named_rows(db.execute(
            f"SELECT {_projection('spans')}, d.turn_timings FROM spans AS d "
            "WHERE d.session_id = ? AND d.span_id = ?",
            (session_id, span_id),
        ))
        if not rows:
            return None
        span = _row("spans", rows[0])
        timings = span.pop("turn_timings")
        turn = _turn_evidence(db, session_id, span_id, timings) if timings is not None else None
        return {"span": span, "turn": turn, "index": status}


class SQLAnalysisReader:
    """Read the public datasets from a consistent SQL snapshot."""

    def __init__(self, index: AnalysisSource):
        self.index = index

    def catalog(self) -> Catalog:
        return catalog(self.index)

    def query(self, request: QueryRequest, *, scope: str = "") -> QueryResult:
        return query(self.index, request, scope=scope)

    def list_spans(self, session_id: str, limit: int, cursor: str | None, *, scope: str = "") -> SpanPage | None:
        return list_spans(self.index, session_id, limit, cursor, scope=scope)

    def get_span(self, session_id: str, span_id: str) -> SpanDetail | None:
        return get_span(self.index, session_id, span_id)
