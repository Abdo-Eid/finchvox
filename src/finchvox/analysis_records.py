"""Project saved LiveKit evidence into the records used by local analysis."""

import json
from dataclasses import dataclass

from finchvox.adapters import get_adapter
from finchvox.conversation import Conversation
from finchvox.livekit_report import report_messages
from finchvox.metrics import Metrics
from finchvox.trace_fields import (
    TURN_STAGE_FIELDS,
    elapsed_ms,
    session_labels,
    span_labels,
    span_timing,
    trace_bounds,
    unique_spans,
)


@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    start_time: int | None
    duration_ms: float | None
    service_name: str | None
    service_version: str | None
    deployment_id: str | None
    agent_turn_count: int
    measured_reply_count: int
    reply_timing_source: str | None
    max_reply_latency_ms: float | None
    max_reply_span_id: str | None
    tool_error_count: int
    # Replay's reply_count and timed_reply_count; None without LiveKit turn spans.
    heard_reply_count: int | None
    timed_reply_count: int | None
    estimated_reply_count: int
    max_estimated_reply_latency_ms: float | None
    max_estimated_reply_span_id: str | None


@dataclass(frozen=True)
class ReplyRecord:
    reply_index: int
    measured_at: int | None
    reply_latency_ms: float
    source: str
    span_id: str | None
    service_name: str | None
    service_version: str | None
    deployment_id: str | None


@dataclass(frozen=True)
class SpanRecord:
    span_id: str
    parent_span_id: str | None
    name: str
    category: str
    start_time: int | None
    relative_time_ms: float | None
    duration_ms: float | None
    first_output_ms: float | None
    is_error: bool
    hidden: bool
    tool_name: str | None
    service_name: str | None
    service_version: str | None
    deployment_id: str | None
    turn_timings: str | None


@dataclass(frozen=True)
class AnalysisRecords:
    session: SessionRecord
    replies: list[ReplyRecord]
    spans: list[SpanRecord]


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value.encode("utf-8")
    return value


_UNKNOWN_LABELS = {"service_name": None, "service_version": None, "deployment_id": None}


def build_analysis_records(
    session_id: str, spans: list[dict], report: dict | None
) -> AnalysisRecords | None:
    """Return LiveKit records, or None for a trace outside the analysis scope."""
    adapter = get_adapter(spans)
    if adapter.get_platform() != "livekit":
        return None

    unique = adapter.normalize_spans([span.copy() for span in unique_spans(spans)])
    origin, end = trace_bounds(unique)
    span_rows = []
    labels_by_id = {}
    for span in unique:
        name = span.get("name", "")
        if not isinstance(name, str):
            raise TypeError("Analysis requires a string span name")
        name.encode("utf-8")
        span_id = _text(span.get("span_id_hex"))
        if not span_id:
            continue
        timing = span_timing(span, origin)
        fields = span["_normalized"]
        labels = {key: _text(value) for key, value in span_labels(span).items()}
        turn_timings = None
        if fields["is_reply"]:
            labels_by_id[span_id] = labels
            turn_timings = json.dumps({
                "reply_latency_ms": timing["reply_latency_ms"],
                **{field: timing[field] for _, field in TURN_STAGE_FIELDS.values()},
            })
        span_rows.append(SpanRecord(
            span_id=span_id,
            parent_span_id=_text(span.get("parent_span_id_hex")),
            name=name,
            category=fields["category"],
            start_time=timing["start_time_unix_nano"],
            relative_time_ms=timing["relative_time_ms"],
            duration_ms=timing["duration_ms"],
            first_output_ms=timing["first_output_ms"],
            is_error=fields["is_error"],
            hidden=fields["hidden"],
            tool_name=_text(fields["tool_name"]),
            **labels,
            turn_timings=turn_timings,
        ))

    # The same inputs as replay's /metrics, so both report the same timings.
    messages = report_messages(report, Conversation(unique).to_dict_list()) if report else []
    metrics = Metrics(unique, report_messages=messages)
    measurements = metrics.reply_measurements() + metrics.estimated_reply_measurements()
    measurements.sort(key=lambda point: (point.timestamp_nano is None, point.timestamp_nano or 0))
    counts = metrics.livekit_turn_counts() or {}

    replies = [
        ReplyRecord(
            reply_index=index,
            measured_at=point.timestamp_nano,
            reply_latency_ms=point.latency_ms,
            source=point.source,
            span_id=point.span_id if point.span_id in labels_by_id else None,
            **(labels_by_id.get(point.span_id, _UNKNOWN_LABELS)
               if point.source == "span" else _UNKNOWN_LABELS),
        )
        for index, point in enumerate(measurements)
    ]
    measured = [reply for reply in replies if reply.source != "estimate"]
    estimated = [reply for reply in replies if reply.source == "estimate"]
    slowest = max(measured, key=lambda reply: reply.reply_latency_ms, default=None)
    slowest_estimate = max(estimated, key=lambda reply: reply.reply_latency_ms, default=None)
    session = SessionRecord(
        session_id=session_id,
        start_time=origin,
        duration_ms=elapsed_ms(origin, end),
        **{key: _text(value) for key, value in session_labels(unique).items()},
        agent_turn_count=sum(span.get("name") == "agent_turn" for span in unique),
        measured_reply_count=len(measured),
        reply_timing_source=slowest.source if slowest else None,
        max_reply_latency_ms=slowest.reply_latency_ms if slowest else None,
        max_reply_span_id=slowest.span_id if slowest else None,
        tool_error_count=sum(row.category == "tool" and row.is_error for row in span_rows),
        heard_reply_count=counts.get("replies"),
        timed_reply_count=counts.get("timed_replies"),
        estimated_reply_count=len(estimated),
        max_estimated_reply_latency_ms=slowest_estimate.reply_latency_ms if slowest_estimate else None,
        max_estimated_reply_span_id=slowest_estimate.span_id if slowest_estimate else None,
    )
    return AnalysisRecords(session, replies, span_rows)
